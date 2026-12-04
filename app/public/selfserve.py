"""The free self-serve check: a roofer names their business, we audit it,
and they get a plain checklist of what a homeowner runs into.

What it is not: the report. The report's three findings are chosen by a
person (never-do 7), so this page never shows model findings. It shows the
measured checks' own notes, in the owner's words, filtered through the same
copy rules the report obeys, with no scores, bands or segments.

What it costs is guarded three ways: Turnstile before anything runs, daily
caps on searches and audits (overall and per hashed IP), and reuse of any
audit of the same business from the last two weeks.

Every run lands on the master list as a lead under its own lead list, so a
person can follow up with the full report.
"""

from __future__ import annotations

import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Sequence

from app.config import get_config
from app.copy_rules import contains_forbidden_dash, sanitize
from app.store import firestore as store

SELF_SERVE_BATCH = "selfserve"
LEAD_LIST_NAME = "Self-serve checks"
PICK_TTL = timedelta(minutes=30)
SEARCHES_PER_DAY = 200          # Places lookups, overall; the audit cap is in config
SEARCHES_PER_VISITOR = 10

_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,24}$")
_ID = re.compile(r"^[A-Za-z0-9_-]{24}$")

try:
    from zoneinfo import ZoneInfo
    _LOCAL: Any = ZoneInfo("America/Denver")
except Exception:  # noqa: BLE001
    _LOCAL = timezone.utc


def new_request_id() -> str:
    return secrets.token_urlsafe(18)    # 24 characters; never a 16 character report slug


def valid_id(request_id: str) -> bool:
    return bool(_ID.match(request_id or ""))


def valid_email(email: str) -> bool:
    return bool(_EMAIL.match(email or "")) and ".." not in email


def today() -> str:
    """Caps reset at midnight where the operators are."""
    return datetime.now(timezone.utc).astimezone(_LOCAL).date().isoformat()


def ip_hash(raw_ip: str) -> str:
    """Guardrail 5: the address is hashed with the server salt, never kept."""
    from app.report.data import hash_ip

    return hash_ip(raw_ip or "unknown", get_config().report_ip_salt)[:24]


def is_roofer(record: Any) -> bool:
    from app.gate import ROOFING_TYPES

    types = set(getattr(record, "types", None) or [])
    return getattr(record, "primary_type", None) in ROOFING_TYPES or bool(types & ROOFING_TYPES)


def match_view(record: Any) -> dict[str, Any]:
    """What the pick page shows about one listing. Nothing here is trusted
    later: the run step looks the business up again by its place id."""
    return {"place_id": record.place_id, "name": record.business_name,
            "address": record.address or ", ".join(x for x in (record.city, record.state) if x),
            "rating": record.rating, "reviews": record.review_count,
            "website": record.domain or ""}


def base_url() -> str:
    cfg = get_config()
    host = cfg.self_serve_host.strip()
    if not host:
        first = next((h for h in re.split(r"[,;\s]+", cfg.public_report_host) if h.strip()), "")
        host = first
    return f"https://{host.split(':')[0]}" if host else ""


def link_for(request_id: str) -> str:
    return f"{base_url()}/check/{request_id}"


def expired(request: Mapping[str, Any], now: datetime | None = None) -> bool:
    created = request.get("created_at")
    if not isinstance(created, datetime):
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return (now or datetime.now(timezone.utc)) - created > PICK_TTL


def recent_audit(place_id: str, *, now: datetime | None = None) -> dict[str, Any] | None:
    """An audit of this business, scored inside the reuse window, or None."""
    window = timedelta(days=max(0, get_config().self_serve_reuse_days))
    now = now or datetime.now(timezone.utc)
    try:
        audits = store.audits_for_prospect(place_id, limit=3)
    except Exception:  # noqa: BLE001 - no reuse is the safe answer
        return None
    for a in audits:
        done = a.get("finished_at")
        if isinstance(done, datetime):
            done = done if done.tzinfo else done.replace(tzinfo=timezone.utc)
            if now - done <= window and a.get("scores"):
                return a
    return None


def suppressed(place_id: str, *, email: str = "", prospect: Mapping[str, Any] | None = None) -> bool:
    """Rule 3. A business or address on the do-not-contact list gets no audit
    and no email from here."""
    p = prospect or {}
    return bool(p.get("suppressed")) or bool(store.suppression_hit(
        store.load_suppressions(), place_id=place_id, domain=p.get("domain"),
        phone=p.get("gbp_phone"), email=email or None))


def save_lead(record: Any, *, email: str, request_id: str) -> None:
    """The business becomes a prospect, on its own lead list, with the
    requester's address kept beside it. A person follows up; nothing here does."""
    from app.markets import resolve_market
    from app.tools.places import prospect_fields

    have = store.get_prospect(record.place_id) or {}
    market = resolve_market(f"{record.city or ''}, {record.state or ''}" if record.city else "self-serve")
    fields = prospect_fields(record, market_id=have.get("market_id") or store.market_id_for(market.name),
                             batch_id=have.get("latest_batch_id") or SELF_SERVE_BATCH)
    fields.update({"source": have.get("source") or "self-serve", "self_serve_email": email,
                   "self_serve_at": store.utcnow(), "self_serve_request": request_id})
    if not have.get("owner_email"):
        fields["owner_email"] = email
    store.upsert_prospect(record.place_id, fields)
    store.mark_lead_list(SELF_SERVE_BATCH, LEAD_LIST_NAME, [record.place_id])


# ── The checklist ─────────────────────────────────────────────────────────────

SECTIONS: tuple[tuple[str, str, str, str], ...] = (
    ("found", "Getting found", "Found", "Whether a homeowner searching for a roofer near them comes across you."),
    ("chosen", "Looking like the one to call", "Your site", "What they see when they land on your site, on a phone."),
    ("booked", "Turning a visit into a booked job", "Booking", "How easily they can reach you or book once they decide."),
)
BOOKED_LIMIT = ("We can see whether these tools are on your site. We cannot see how fast "
                "your team answers, so a quick office may already cover what is listed here.")
TOP_FIXES = 3
GOOD_LOAD_SECONDS = 2.5     # Google's own line for a good main-content load time

# Per check: an icon, and a few words for a failure and for a pass. Written
# here, in the owner's words, never by a model. A check not listed shows its
# sentence alone.
HEADLINES: dict[str, tuple[str, str, str]] = {
    "F2": ("tag", "Listed under the wrong trade", "Listed as a roofer"),
    "F3": ("star", "Fewer reviews than rivals", "Plenty of reviews"),
    "F4": ("star", "Star rating holds you back", "Strong star rating"),
    "F5": ("star", "No recent reviews", "Fresh reviews"),
    "F7": ("phone", "Phone numbers do not match", "Phone matches Google"),
    "F8": ("pin", "Not in the map results", "Shows up on the map"),
    "F9": ("search", "Not on page one", "On page one of Google"),
    "F10": ("pin", "Nearby towns not covered", "Nearby towns covered"),
    "F11": ("page", "Site looks untouched", "Site recently updated"),
    "F12": ("search", "No ads on key searches", "Advertising on key searches"),
    "F14": ("star", "Reviews hidden from Google", "Reviews visible to Google"),
    "F15": ("page", "Google cannot read your details", "Business details readable"),
    "C1": ("alert", "Site does not load", "Site loads"),
    "C2": ("phone", "Hard to use on phones", "Works on a phone"),
    "C3": ("bolt", "Slow on a phone", "Quick on a phone"),
    "C4": ("clock", "Slow to show anything", "Shows up fast"),
    "C5": ("phone", "Phone number buried", "Phone number up front"),
    "C6": ("phone", "No tap-to-call", "Tap-to-call works"),
    "C7": ("page", "No clear next step", "Clear next step"),
    "C8": ("page", "Long contact form", "Short contact form"),
    "C10": ("star", "No reviews on your site", "Reviews on your site"),
    "C11": ("shield", "License not shown", "License shown"),
    "C12": ("shield", "No manufacturer credential", "Manufacturer credential shown"),
    "C13": ("shield", "No warranty spelled out", "Warranty spelled out"),
    "C14": ("tag", "No financing mentioned", "Financing offered"),
    "C15": ("shield", "No help with storm claims", "Storm claim help"),
    "C16": ("clock", "Site looks dated", "Site looks current"),
    "C17": ("shield", "First look lacks trust", "Looks trustworthy"),
    "B1": ("calendar", "Cannot book online", "Online booking"),
    "B2": ("page", "Contact form has problems", "Contact form works"),
    "B3": ("chat", "No way to text you", "Texting offered"),
    "B4": ("chat", "No live chat", "Live chat available"),
    "B5": ("clock", "No reply time promised", "Reply time promised"),
    "B7": ("clock", "No after-hours coverage", "After-hours covered"),
}


def _clean(note: Any) -> str:
    """One check's note, as a contractor may read it, or "" when it fails a
    copy rule: a tool's name, a score, an internal word, a dash."""
    from app.agents.diagnostician import _MECHANISM_WORDS, _SCORE_WORDS
    from app.report.data import forbidden_terms_in

    text, _ = sanitize(" ".join(str(note or "").split()))
    if not text or len(text) > 400:
        return ""
    if _MECHANISM_WORDS.search(text) or _SCORE_WORDS.search(text) or forbidden_terms_in(text):
        return ""
    if contains_forbidden_dash(text):
        return ""
    return text if text[-1] in ".!?" else text + "."


def _observed(checks: Sequence[Mapping[str, Any]], code: str) -> Mapping[str, Any] | None:
    """What a check that ran recorded, or None when it did not run."""
    c = next((c for c in checks if c.get("code") == code), None)
    if not c or c.get("status") not in ("pass", "fail"):
        return None
    return c.get("observed") or {}


def speed(checks: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """The load-time bar: how long their main content took on a phone, against
    Google's 2.5 second line. Only when it was measured."""
    seen = _observed(checks, "C4")
    seconds = (seen or {}).get("lcp_seconds")
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    scale = max(seconds, GOOD_LOAD_SECONDS) * 1.15
    kind = "good" if seconds <= GOOD_LOAD_SECONDS else "ok" if seconds <= 4 else "poor"
    return {"seconds": round(seconds, 1), "good": GOOD_LOAD_SECONDS, "kind": kind,
            "width": round(100 * seconds / scale), "mark": round(100 * GOOD_LOAD_SECONDS / scale)}


def search(checks: Sequence[Mapping[str, Any]], city: str) -> dict[str, Any] | None:
    """Where they came up on the two searches the audit ran. Only the slots a
    search actually measured; other roofers are not named."""
    from app.tools.serp import MAP_PACK_QUERY, ORGANIC_QUERY

    m, o = _observed(checks, "F8"), _observed(checks, "F9")
    if m is None and o is None or not city:
        return None
    out: dict[str, Any] = {}
    if m is not None:
        names = [str(n) for n in m.get("map_pack_top") or [] if str(n).strip()][:3]
        # The rank on the page whose names we hold; older audits only have
        # the best rank over both searches, and no names to draw.
        rank = m.get("map_query_rank") if "map_query_rank" in m else m.get("map_pack_rank")
        out["map"] = {"query": str(m.get("map_query") or MAP_PACK_QUERY.format(city=city)), "rank": rank,
                      "in_top": isinstance(rank, int) and rank <= 3,
                      "slots": [{"n": i, "name": name, "you": i == rank} for i, name in enumerate(names, 1)]}
    if o is not None:
        rank = o.get("organic_rank")
        out["web"] = {"query": ORGANIC_QUERY.format(city=city), "rank": rank,
                      "page": (1 + (rank - 1) // 10) if isinstance(rank, int) else None}
    return out


def checklist(checks: Sequence[Mapping[str, Any]], definitions: Mapping[str, Mapping[str, Any]],
              *, city: str = "") -> dict[str, Any]:
    """The page's content. Only checks that ran; nothing is inferred.

    journey  one tile per section: how many to fix, how many working
    top      the biggest fixes, by the points the criteria give them
    sections every item, for the folded "everything we checked"
    """
    items = []
    for c in checks:
        code = str(c.get("code"))
        d = definitions.get(code) or {}
        if d.get("section") not in ("found", "chosen", "booked") or c.get("status") not in ("pass", "fail"):
            continue
        line = _clean(c.get("note"))
        if not line:
            continue
        icon, bad, good = HEADLINES.get(code, ("check", "", ""))
        failed = c["status"] == "fail"
        items.append({"code": code, "section": d["section"], "failed": failed, "line": line,
                      "headline": bad if failed else good, "icon": icon if failed or icon != "alert" else "check",
                      "points": int(d.get("points") or 0), "order": int(d.get("sort_order") or 0)})
    items.sort(key=lambda i: (not i["failed"], -i["points"], i["order"]))
    fixes = [i for i in items if i["failed"]]
    journey, sections = [], []
    for key, title, short, lede in SECTIONS:
        mine = [i for i in items if i["section"] == key]
        n_fix = sum(1 for i in mine if i["failed"])
        n_win = len(mine) - n_fix
        journey.append({"key": key, "title": short, "fixes": n_fix, "wins": n_win,
                        "state": "none" if not mine else "fix" if n_fix else "ok"})
        if mine:
            sections.append({"key": key, "title": title, "lede": lede,
                             "fixes": [i for i in mine if i["failed"]], "wins": [i for i in mine if not i["failed"]],
                             "limit": BOOKED_LIMIT if key == "booked" else ""})
    top = fixes[:TOP_FIXES]
    return {"journey": journey, "top": top, "sections": sections, "fixes": len(fixes),
            "wins": len(items) - len(fixes), "booked_in_top": any(i["section"] == "booked" for i in top),
            "limit": BOOKED_LIMIT, "speed": speed(checks), "search": search(checks, city)}


# ── The job ───────────────────────────────────────────────────────────────────


def send_link(request: Mapping[str, Any]) -> str:
    """Email the requester their link, once. Returns what happened, in words
    the console's job log can carry. Never raises."""
    from app.tools import mailer

    rid = str(request.get("request_id") or "")
    if request.get("emailed_at"):
        return "already emailed"
    if not mailer.configured():
        return "email is not set up; the link is on screen"
    email = str(request.get("email") or "")
    if not valid_email(email):
        return "no usable address"
    prospect = store.get_prospect(str(request.get("place_id") or "")) or {}
    if suppressed(str(request.get("place_id") or ""), email=email, prospect=prospect):
        store.update_self_serve(rid, {"email_skipped": "suppressed"})
        return "not emailed: on the do-not-contact list"
    fixes = None
    if request.get("audit_id"):
        try:
            defs = {d["code"]: d for d in store.all_check_defs()}
            fixes = checklist(store.audit_checks(str(request["audit_id"])), defs)["fixes"]
        except Exception:  # noqa: BLE001 - the email reads fine without the count
            fixes = None
    try:
        message_id = mailer.send_report_link(to=email, business=str(prospect.get("business_name") or "your business"),
                                             url=link_for(rid), fixes=fixes,
                                             logo_url=f"{base_url()}/static/relay-mark.png" if base_url() else "")
    except Exception as exc:  # noqa: BLE001 - the page still has the link
        store.update_self_serve(rid, {"email_error": f"{type(exc).__name__}: {exc}"[:300]})
        return f"email failed: {exc}"
    store.update_self_serve(rid, {"emailed_at": store.utcnow(), "email_id": message_id})
    return "emailed"


async def run(request_id: str, *, log: Callable[[str], None] = lambda line: None) -> dict[str, Any]:
    """Audit the business a request picked, or reuse a recent audit, then
    email the link. The request's status is what the visitor's page shows."""
    import asyncio

    request = await asyncio.to_thread(store.get_self_serve, request_id)
    if request is None:
        raise RuntimeError(f"no self-serve request {request_id}")
    place_id = str(request.get("place_id") or "")
    prospect = await asyncio.to_thread(store.get_prospect, place_id)
    if prospect is None:
        raise RuntimeError(f"no prospect {place_id}")
    await asyncio.to_thread(store.update_self_serve, request_id, {"status": "running"})
    try:
        reused = await asyncio.to_thread(recent_audit, place_id)
        if reused:
            audit_id = str(reused["audit_id"])
            log(f"Reusing the audit from {reused.get('finished_at')}")
        else:
            from app.agents.audit_graph import audit_via_graph
            from app.markets import resolve_market

            log(f"Auditing {prospect.get('business_name')}")
            definitions = await asyncio.to_thread(store.all_check_defs)
            outcome = await audit_via_graph(
                prospect, resolve_market(str(prospect.get("city") or "")), definitions,
                batch_id=SELF_SERVE_BATCH, persist=True, on_event=lambda a, t: log(f"{a}: {t}"))
            audit_id = outcome.audit_id
    except Exception as exc:
        await asyncio.to_thread(store.update_self_serve, request_id,
                                {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]})
        raise
    await asyncio.to_thread(store.update_self_serve, request_id,
                            {"status": "done", "audit_id": audit_id, "reused": bool(reused),
                             "finished_at": store.utcnow()})
    request = {**request, "request_id": request_id, "place_id": place_id, "audit_id": audit_id}
    emailed = await asyncio.to_thread(send_link, request)
    log(f"Link: {emailed}")
    try:
        note = f"Ran the free website check themselves. Link {emailed}" + (
            f" to {request.get('email')}." if emailed == "emailed" else ".")
        await asyncio.to_thread(store.add_deal_note, place_id, note, by="self-serve")
    except Exception:  # noqa: BLE001 - a note is not the result
        pass
    return {"request_id": request_id, "audit_id": audit_id, "reused": bool(reused), "email": emailed}
