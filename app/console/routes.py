"""Console routes. Every mutating action is a POST that starts a job.

Two shapes only:
  GET  renders a page from Firestore
  POST validates CSRF, creates a job, publishes it, redirects to the job view

The session gate is middleware, not a line in each handler. FastAPI validates a
form body before the handler runs, so a per-handler check answered an
unauthenticated POST with a 422 describing the fields it wanted. Middleware also
means a route added later is covered by construction rather than by memory.

Nothing long runs inside a request. Cloud Run throttles CPU once a response is
sent, so a sweep started in a handler would be killed halfway; instead the job
goes over Pub/Sub to a worker, which is the same path audits already take.

There is one send route, `outreach/{prospect_id}/send`, and it sends one email
a person has read and pressed Send on, from their own mailbox (rule 4 as
amended Sep 17, 2026). It is the only caller of `gmail.send_message` in the
package and a test holds it to that. `log-touch` records a send made from
somewhere else so the sequence clock moves; it transmits nothing.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlparse

from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, RedirectResponse

from app import findings_edit, jobs
from app.config import get_config
from app.console import views
from app.console import auth
from app.console.auth import check_csrf, csrf_token
from app.markets import known_markets
from app.store import firestore as store
from app.tools.pubsub import publish_job

router = APIRouter(prefix="/console")

log = logging.getLogger("relay.console")


def _caller_fingerprint(request: Request) -> str:
    """Guardrail 5: never store or log a raw IP. Salted hash, first 12 chars,
    which is enough to see one source hammering the form and nothing more."""
    raw = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    salt = get_config().report_ip_salt
    if not raw:
        return "unknown"
    return hashlib.sha256(f"{salt}:{raw}".encode()).hexdigest()[:12]

_HTML_HEADERS = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "private, no-store"}


def _page(html: str) -> Response:
    return Response(content=html, media_type="text/html; charset=utf-8",
                    headers=_HTML_HEADERS)


def _redirect(path: str) -> RedirectResponse:
    return RedirectResponse(url=path, status_code=303)


def _host(request: Request) -> str:
    """The hostname the caller asked for. X-Forwarded-Host first, because
    Firebase Hosting proxies with Host rewritten to the run.app name."""
    forwarded = (request.headers.get("x-forwarded-host") or "").split(",")[0]
    host = forwarded.strip() or request.headers.get("host") or ""
    return host.split(":")[0].strip().lower()


def _back(request: Request, default: str) -> str:
    """Where to send the operator after an action: the page they came from,
    if it is ours. A Referer on another host is discarded, never followed."""
    referer = request.headers.get("referer") or ""
    if referer:
        parsed = urlparse(referer)
        if parsed.netloc.split(":")[0].lower() == _host(request) and parsed.path.startswith("/"):
            query = [(k, v) for k, v in parse_qsl(parsed.query) if k not in ("notice", "detail")]
            return parsed.path + (f"?{urlencode(query)}" if query else "")
    return default


def _with_notice(path: str, code: str, detail: str = "") -> str:
    """A redirect target carrying a notice. Only the session cookie survives
    Firebase Hosting, so a flash rides the query string instead."""
    joiner = "&" if "?" in path else "?"
    return f"{path}{joiner}{urlencode({'notice': code, 'detail': str(detail)[:views.NOTICE_DETAIL_CAP]})}"


def _soft(fn: Any, default: Any, *args: Any, **kwargs: Any) -> Any:
    """A read whose failure degrades one card rather than the whole page.
    Logged, never raised: an unpatched store call in a test, or a Firestore
    hiccup in the ledger, must not take the prospect page down with it."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - by design
        log.warning("%s failed: %s: %s", getattr(fn, "__name__", fn), type(exc).__name__, exc)
        return default


def _report_url(request: Request, slug: str | None) -> str | None:
    """The address a contractor opens. The configured public host when there
    is one, else the host this request arrived on, which behind Firebase is
    the custom domain and not the run.app name."""
    if not slug:
        return None
    raw = get_config().public_report_host
    first = next((part for part in re.split(r"[,;\s]+", raw) if part.strip()), "")
    host = first.split(":")[0] if first else (_host(request) or request.url.netloc)
    scheme = "https" if first else (request.headers.get("x-forwarded-proto") or request.url.scheme)
    return f"{scheme}://{host}/{slug}"


def _notice(request: Request) -> tuple[str, str] | None:
    return views.notice_from(request.query_params.get("notice"),
                             request.query_params.get("detail"))


async def _start(request: Request, csrf: str | None, kind: str, params: dict[str, Any],
                 label: str) -> Response:
    """Validate, record the job, publish it, send the operator to watch it."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    job_id = await asyncio.to_thread(jobs.create, kind, params, label=label)
    try:
        await asyncio.to_thread(publish_job, job_id, kind)
    except Exception as exc:  # noqa: BLE001 - a job nobody will run must say so
        await asyncio.to_thread(jobs.fail, job_id, f"could not queue: {exc}")
    return _redirect(f"/console/jobs/{job_id}")


# ── Run ───────────────────────────────────────────────────────────────────────


@router.post("/login", include_in_schema=False)
async def login(request: Request, password: str = Form(""),
                next: str = Form("/console")) -> Response:
    """Accept the password and start a session.

    The one console route that answers without one, which is what login means.
    A wrong password costs a second before it says so.
    """
    if auth.password_matches(password):
        return auth.grant(request, next)

    await asyncio.sleep(auth.FAILED_ATTEMPT_DELAY_SECONDS)
    log.warning("console login failed from %s", _caller_fingerprint(request))
    return auth.login_response(request, error="That password is not right.",
                               next_path=next)


@router.post("/logout", include_in_schema=False)
async def logout(request: Request, csrf: str = Form(None)) -> Response:
    """Sign out. A POST with CSRF like every other mutating route, so a page
    somebody else controls cannot log the operator out with an image tag."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    response = _redirect("/console")
    auth.clear_session(response, request)
    return response


@router.get("")
@router.get("/")
async def run_screen(request: Request, owner: str = "") -> Response:
    """Today. Each read is soft: the home screen should open even when one
    collection will not, and say less rather than nothing."""
    def lists() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        rows = _soft(_master_rows, []) or []
        return rows, _call_list_summaries(_soft(store.all_call_lists, []) or [], rows, [])

    active, (rows, call_lists) = await asyncio.gather(
        asyncio.to_thread(_soft, jobs.active, []),
        asyncio.to_thread(lists),
    )
    return _page(views.render_today(
        csrf=csrf_token(request), active_jobs=active or [], rows=rows, call_lists=call_lists,
        operators=get_config().operators, owner=owner, notice=_notice(request)
    ))


@router.post("/sweep")
async def start_sweep(request: Request, market: str = Form(...),
                      limit: int = Form(100), audit_limit: int = Form(0),
                      csrf: str = Form(None)) -> Response:
    """Run a city: sweep it, and with an audit limit, audit the passers too.
    The sweep job queues the audits itself when it finishes; leads land on
    the master list as each audit is scored."""
    audit_limit = max(0, min(int(audit_limit), 300))
    params: dict[str, Any] = {"market": market, "limit": max(1, min(int(limit), 300)),
                              "lead_list": True}
    if audit_limit:
        params["audit_limit"] = audit_limit
    label = f"Run {market}, audit up to {audit_limit}" if audit_limit else f"Sweep {market}"
    return await _start(request, csrf, jobs.KIND_SWEEP, params, label)


@router.post("/dispatch")
async def start_dispatch(request: Request, batch_id: str = Form(...),
                         market: str = Form(...), limit: int = Form(0),
                         csrf: str = Form(None)) -> Response:
    return await _start(request, csrf, jobs.KIND_DISPATCH,
                        {"batch_id": batch_id, "market": market,
                         "limit": max(0, min(int(limit), 300))},
                        f"Dispatch {batch_id}")


# ── One roofer, by hand ───────────────────────────────────────────────────────

MANUAL_BATCH = "manual"


async def _matches(q: str, *, maps: bool = False) -> list[dict[str, Any]]:
    """Matches for what was typed, each with what we already hold. From the
    Places API, or with maps=True from Google Maps itself (paid, cached), for
    listings the API has not caught up with."""
    if maps:
        from app.tools.maps_lookup import find
    else:
        from app.tools.places import find_business as find

    records = await find(q)

    def known() -> list[dict[str, Any]]:
        rules = store.load_suppressions()
        out = []
        for r in records:
            have = store.get_prospect(r.place_id) or {}
            out.append({"record": r, "audit_id": have.get("latest_audit_id") or "",
                        "suppressed": bool(have.get("suppressed")) or bool(store.suppression_hit(
                            rules, place_id=r.place_id, domain=r.domain, phone=r.gbp_phone))})
        return out

    return await asyncio.to_thread(known)


@router.get("/add")
async def add_screen(request: Request, q: str = "", maps: int = 0) -> Response:
    """Look up one roofer on Google Maps by name and town, to audit them
    outside a sweep: a referral, someone met at a supply house."""
    q = " ".join(q.split())[:200]
    matches, error = [], ""
    if q:
        try:
            matches = await _matches(q, maps=bool(maps))
        except Exception as exc:  # noqa: BLE001 - a failed lookup is a line on the page
            log.warning("business lookup failed: %s", exc)
            error = "Google Maps did not answer. Try again in a minute."
    return _page(views.render_add(q=q, matches=matches, error=error, maps=bool(maps),
                                  csrf=csrf_token(request), notice=_notice(request)))


@router.post("/add")
async def add_prospect(request: Request, q: str = Form(""), place_id: str = Form(""),
                       maps: str = Form(""), csrf: str = Form(None)) -> Response:
    """Save the business picked from the lookup and audit it, the same audit a
    sweep runs. The gate is skipped: a person chose this one. Suppression is
    not. The job comes back to the new prospect page."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app.markets import resolve_market
    from app.tools.places import prospect_fields

    back = f"/console/add?{urlencode({'q': q, **({'maps': 1} if maps else {})})}"
    # The lookup again, not hidden form fields: it is cached, so it is free,
    # and nothing about the business comes from the browser.
    try:
        found = await _matches(q, maps=bool(maps))
    except Exception as exc:  # noqa: BLE001
        return _redirect(_with_notice(back, "not_queued", f"Google Maps did not answer: {exc}"))
    match = next((m for m in found if m["record"].place_id == place_id), None)
    if match is None:
        return _redirect(_with_notice(back, "not_queued", "That business is no longer in the results. Search again."))
    if match["suppressed"]:
        return _redirect(_with_notice(back, "not_queued", "That business is on the do-not-contact list."))
    record = match["record"]

    def save() -> None:
        have = store.get_prospect(record.place_id) or {}
        market = resolve_market(f"{record.city or ''}, {record.state or ''}" if record.city else "manual")
        fields = prospect_fields(record, market_id=have.get("market_id") or store.market_id_for(market.name),
                                 batch_id=MANUAL_BATCH)
        fields.update({"source": have.get("source") or "manual", "added_by_hand_at": store.utcnow(),
                       # Found on the map, not in the Places feed: no review
                       # dates or hours, so those checks skip.
                       **({"listing_source": "maps_search"} if maps else {})})
        store.upsert_prospect(record.place_id, fields)

    await asyncio.to_thread(save)
    audit_id = store.audit_doc_id(record.place_id, MANUAL_BATCH)
    return await _start(request, csrf, jobs.KIND_AUDIT,
                        {"place_id": record.place_id, "batch_id": MANUAL_BATCH,
                         "return_to": f"/console/audits/{audit_id}"},
                        f"Audit {record.business_name}")


_AUDIT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DRAFT_MAX = 100  # a sweep's call list; the job drafts a few at a time


@router.post("/draft")
async def start_draft(request: Request, batch_id: str = Form(...), top: str = Form("all"),
                      audit_ids: str = Form(""), csrf: str = Form(None)) -> Response:
    """Draft findings for the prospects ticked on the call list, or for the
    top N (or all) that have none yet. Prospects with findings are skipped by
    the job, so this never overwrites anything a person chose."""
    picked = [a for a in (x.strip() for x in audit_ids.split(",")) if _AUDIT_ID.match(a)][:DRAFT_MAX]
    if audit_ids.strip():
        if not picked:
            return _redirect(_with_notice(_back(request, f"/console/batches/{batch_id}"),
                                          "not_queued", "Tick at least one prospect."))
        params = {"batch_id": batch_id, "audit_ids": picked}
        label = f"Draft findings for {len(picked)} selected"
    elif top.strip().lower() == "all":
        params = {"batch_id": batch_id, "top": 0}
        label = "Draft findings for every prospect without them"
    else:
        try:
            n = max(1, min(int(top), DRAFT_MAX))
        except ValueError:
            n = 10
        params = {"batch_id": batch_id, "top": n}
        label = f"Draft findings for the top {n} without them"
    return await _start(request, csrf, jobs.KIND_DRAFT, params, label)


# ── Jobs ──────────────────────────────────────────────────────────────────────


@router.get("/jobs")
async def jobs_screen(request: Request) -> Response:
    return _page(views.render_jobs(await asyncio.to_thread(jobs.recent, 40), notice=_notice(request)))


@router.get("/jobs/{job_id}.json")
async def job_json(job_id: str, request: Request) -> Response:
    record = await asyncio.to_thread(jobs.get, job_id)
    if record is None:
        return JSONResponse({"error": "not found"}, status_code=404)
    return JSONResponse({
        "job_id": job_id,
        "status": record.get("status"),
        "status_html": views.status_pill(record.get("status") or ""),
        "log": [{"line": entry.get("line", "")} for entry in (record.get("log") or [])],
        "result": record.get("result") or {},
        "error": record.get("error"),
    }, headers={"Cache-Control": "no-store"})


@router.get("/jobs/{job_id}")
async def job_screen(job_id: str, request: Request) -> Response:
    record = await asyncio.to_thread(jobs.get, job_id)
    if record is None:
        return Response(status_code=404)
    return _page(views.render_job(record, csrf=csrf_token(request), notice=_notice(request)))


# ── Hunter ────────────────────────────────────────────────────────────────────

HUNTER_PARALLEL = 5


@router.post("/contacts/hunter")
async def hunter_search(request: Request, batch_id: str = Form(""), audit_ids: str = Form(""),
                        prospect_id: str = Form(""), csrf: str = Form(None)) -> Response:
    """Look up addresses with Hunter for the prospects a person picked.

    From the call list (ticked rows), only prospects with no usable address
    are searched: a credit spent on a prospect we can already write to is a
    credit wasted. From one prospect's page it always searches. Suppressed
    prospects and prospects with no domain are never searched. Sends nothing.
    """
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from concurrent.futures import ThreadPoolExecutor

    from app.tools import hunter

    explicit = bool(prospect_id.strip())

    def run() -> tuple[bool, str]:
        cfg = get_config()
        if not cfg.hunter_api_key:
            return False, "HUNTER_API_KEY is not set, so nothing was searched."
        if explicit:
            targets = [prospect_id.strip()]
        else:
            wanted = {a for a in (x.strip() for x in audit_ids.split(",")) if _AUDIT_ID.match(a)}
            targets = [str(a.get("prospect_id")) for a in store.audits_for_batch(batch_id)
                       if (a.get("audit_id") or a.get("id")) in wanted and a.get("prospect_id")]
            if not targets:
                return False, "Tick at least one prospect."
        prospects = store.prospects_by_id(targets)
        rules = store.load_suppressions()
        queue, notes = [], {"has an address": 0, "no website": 0, "suppressed": 0}
        for pid in targets:
            pr = prospects.get(pid) or {}
            if store.suppression_hit(rules, place_id=pid, domain=pr.get("domain"),
                                     phone=pr.get("gbp_phone"), email=pr.get("owner_email")):
                notes["suppressed"] += 1
            elif not pr.get("domain"):
                notes["no website"] += 1
            elif pr.get("owner_email") and not explicit:
                notes["has an address"] += 1
            else:
                queue.append((pid, str(pr["domain"])))

        month = store.utcnow().strftime("%Y-%m")
        room = max(0, cfg.hunter_monthly_cap - store.hunter_searches(month))
        skipped = "; ".join(f"{n} {why}" for why, n in notes.items() if n)
        if not queue:
            return False, f"Nobody to search ({skipped or 'nothing picked'})."
        if room <= 0:
            return False, (f"This month's cap of {cfg.hunter_monthly_cap} Hunter searches is used up "
                           "(HUNTER_MONTHLY_CAP).")
        capped = len(queue) > room
        queue = queue[:room]

        def one(item: tuple[str, str]) -> bool:
            pid, domain = item
            rows = [hunter.to_contact(f, domain=domain) for f in hunter.domain_search(domain)]
            store.bump_hunter_searches(month)
            return bool(store.set_hunter_contacts(pid, rows))

        found = searched = 0
        problem = ""
        with ThreadPoolExecutor(max_workers=HUNTER_PARALLEL) as pool:
            futures = [pool.submit(one, item) for item in queue]
            for fut in futures:
                try:
                    found += fut.result()
                    searched += 1
                except hunter.HunterUnavailable as exc:
                    problem = str(exc)
        if not searched:
            return False, problem or "Hunter searched nothing."
        left = hunter.searches_left()
        parts = [f"Found a usable address for {found} of {searched} searched."]
        if skipped:
            parts.append(f"Skipped {skipped}.")
        if capped:
            parts.append("Stopped at the monthly cap.")
        if problem:
            parts.append(problem)
        if left is not None:
            parts.append(f"{left} Hunter searches left this month.")
        return True, " ".join(parts)

    ok, detail = await asyncio.to_thread(run)
    back = _back(request, f"/console/batches/{batch_id}" if batch_id else "/console/batches")
    target = _with_notice(back, "hunter_done" if ok else "hunter_failed", detail)
    return _redirect(target + "#email" if explicit and back.startswith("/console/audits/") else target)


# ── Master list ───────────────────────────────────────────────────────────────
# Every prospect any sweep found, one row each. Status, owner and pain are a
# person's call (deals/{prospect_id}); the email stage is the ledger's. Call
# lists are saved filters over the same rows.


def _master_rows() -> list[dict[str, Any]]:
    """One read per collection; the rows are assembled in leads.build."""
    from app.console import leads

    return leads.build(audits=store.finished_audits(), sequences=store.all_sequences(),
                       prospects={p["place_id"]: p for p in store.all_prospects() if p.get("place_id")},
                       touches=store.all_touches(), replies=store.all_replies(),
                       deals=_soft(store.all_deals, {}))


def _csv_response(records: list[dict[str, Any]], columns: tuple[str, ...], name: str) -> Response:
    import csv
    import io

    from fastapi.responses import StreamingResponse

    def stream():
        buf = io.StringIO()
        writer = csv.writer(buf)
        yield "\ufeff"
        writer.writerow(columns)
        yield buf.getvalue(); buf.seek(0); buf.truncate(0)
        for record in records:
            writer.writerow([record.get(c, "") for c in columns])
            yield buf.getvalue(); buf.seek(0); buf.truncate(0)

    return StreamingResponse(stream(), media_type="text/csv; charset=utf-8",
                             headers={**_HTML_HEADERS,
                                      "Content-Disposition": f'attachment; filename="{name}"'})


def _console_base(request: Request) -> str:
    scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
    return f"{scheme}://{_host(request) or request.url.netloc}"


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "leads"


@router.get("/leads")
async def leads_screen(request: Request, view: str = "table", tab: str = "") -> Response:
    """The master list, narrowed by the query string's filters."""
    from app.console import leads

    filters = leads.Filters.from_query(request.query_params)
    rows, runs = await asyncio.to_thread(lambda: (_master_rows(), _soft(store.lead_list_batches, [])))
    return _page(views.render_leads(rows, filters=filters, view=view, tab=tab,
                                    operators=get_config().operators, runs=runs,
                                    csrf=csrf_token(request), notice=_notice(request)))


@router.get("/leadlists")
async def lead_lists_screen(request: Request) -> Response:
    """Every city run as its own lead list: what it found, what passed, what
    was audited, and how the audited ones split between phone and website."""
    from app import painpoint
    from app.console import leads

    rows, runs = await asyncio.to_thread(lambda: (_master_rows(), _soft(store.lead_list_batches, [])))
    summaries = []
    for b in runs:
        bid = str(b["batch_id"])
        mine = [r for r in rows if bid in r["lead_lists"]]
        audited = [r for r in mine if r["audited"]]
        summaries.append({
            "batch_id": bid, "label": leads.run_label(b),
            "found": len(mine), "passed": sum(1 for r in mine if r["gated_in"]),
            "audited": len(audited),
            "phone": sum(1 for r in audited if r["pain"] == painpoint.PHONE),
            "website": sum(1 for r in audited if r["pain"] == painpoint.WEBSITE),
            "unknown": sum(1 for r in audited if not r["pain"]),
            "worked": sum(1 for r in mine if r["status"] != "new"),
        })
    return _page(views.render_lead_lists(summaries, csrf=csrf_token(request), markets=known_markets(),
                                         notice=_notice(request)))


@router.get("/leads/export.csv")
async def export_leads(request: Request, tab: str = "all") -> Response:
    from datetime import datetime, timezone

    from app.console import leads

    filters = leads.Filters.from_query(request.query_params)
    rows = await asyncio.to_thread(_master_rows)
    shown = leads.filter_rows(leads.apply(rows, filters), tab=tab)
    name = f"master-list-{datetime.now(timezone.utc):%Y%m%d}.csv"
    return _csv_response(leads.csv_rows(shown, console_base=_console_base(request)),
                         leads.CSV_COLUMNS, name)


def _apply_status(prospect_id: str, status: str) -> str:
    """Record a status and its side effects. Any status past a conversation
    closes an open email sequence, so no follow-up reaches someone already in
    talks or who said no. Do not contact also suppresses, permanently, the
    same as the suppression form. Sends nothing."""
    from app import outreach
    from app.console import leads

    label = leads.STATUS_LABELS[status]
    store.set_deal(prospect_id, status=status)
    said = f"{label}."
    if status == "do_not_contact":
        store.add_suppression("place_id", prospect_id, "do not contact (master list)")
        store.mark_suppressed(prospect_id, "do not contact (master list)")
        said = f"{label}. Suppressed for good."
    if status in leads.STOPS_EMAIL:
        row = store.get_sequence(prospect_id)
        if row:
            seq = outreach.Sequence.from_dict(row)
            closed = outreach.close(seq, f"status: {label.lower()}")
            if closed is not seq:
                store.save_sequence(closed)
                said += " Follow-up emails stopped."
    return said


_ID = re.compile(r"^[A-Za-z0-9_\-]{1,200}$")


@router.get("/leads/{prospect_id}/panel")
async def lead_panel(prospect_id: str, request: Request,
                     after: str = Query("", alias="next")) -> Response:
    """The call panel for one lead, as a fragment the list page drops into its
    dialog: who to call, what to say, what happened so far, and the form that
    records the outcome. Read on demand, so the list itself stays light."""
    from app.console import callnotes, leads

    def load() -> Any:
        prospect = store.get_prospect(prospect_id)
        if prospect is None:
            return None
        deal = _soft(store.get_deal, None, prospect_id) or {}
        sequence = _soft(store.get_sequence, None, prospect_id)
        touches = _soft(store.touches_for, [], prospect_id) or []
        replies = _soft(store.replies_for, [], prospect_id) or []
        audits = _soft(store.audits_for_prospect, [], prospect_id) or []
        row = leads.one(prospect_id, prospect=prospect, audits=audits, sequence=sequence,
                        touches=touches, replies=replies, deal=deal)
        audit = next((a for a in audits if a.get("audit_id") == row["audit_id"]), None) or {}
        checks, definitions, findings = [], {}, None
        if audit:
            checks = _soft(store.audit_checks, [], row["audit_id"]) or []
            definitions = {d["code"]: d for d in (_soft(store.all_check_defs, []) or [])}
            findings = _soft(store.get_draft_findings, None, row["audit_id"])
        notes = callnotes.build(prospect=prospect, audit=audit, checks=checks, definitions=definitions,
                                findings_doc=findings, touches=touches, replies=replies,
                                report_url=_report_url(request, audit.get("report_slug")))
        reasons = callnotes.pain_reasons(row["pain"], checks, has_website=bool(prospect.get("website_url")))
        return row, notes, reasons, leads.history(touches, replies, deal)

    loaded = await asyncio.to_thread(load)
    if loaded is None:
        return Response(status_code=404, content="no such lead")
    row, notes, reasons, history = loaded
    return _page(views.render_panel(row=row, notes=notes, reasons=reasons, history=history,
                                    operators=get_config().operators,
                                    next_id=after if _ID.match(after or "") else "",
                                    csrf=csrf_token(request)))


def _reopen(back: str, prospect_id: str) -> str:
    """The list the operator was on, set to open the panel on another lead."""
    parsed = urlparse(back)
    query = [(k, v) for k, v in parse_qsl(parsed.query) if k != "open"]
    if prospect_id:
        query.append(("open", prospect_id))
    return parsed.path + (f"?{urlencode(query)}" if query else "")


@router.post("/leads/{prospect_id}/outcome")
async def record_outcome(prospect_id: str, request: Request) -> Response:
    """What happened on a call, in one go: the status, a callback day, a note,
    and who owns the lead. Same side effects as setting each by hand. Sends
    nothing and places no call; the call itself happened in Quo."""
    from datetime import date

    from app import painpoint
    from app.console import leads

    form = await request.form()
    if not check_csrf(request, form.get("csrf")):
        return Response(status_code=403, content="stale form, reload the page")
    back = _reopen(_back(request, "/console/leads"), "")
    status = str(form.get("status") or "")
    owner = str(form.get("owner") or "")
    pain = str(form.get("pain") or "")
    note = " ".join(str(form.get("note") or "").split())[:1000]
    callback_raw = str(form.get("callback_on") or "").strip()
    go_next = str(form.get("go") or "") == "next"
    next_id = str(form.get("next") or "")
    next_id = next_id if _ID.match(next_id) else ""

    if status and status not in leads.BY_KEY:
        return _redirect(_with_notice(back, "lead_rejected", f"Not a status: {status}"))
    if owner and owner != leads.UNOWNED and owner not in get_config().operators:
        return _redirect(_with_notice(back, "lead_rejected", f"Not an operator: {owner}"))
    if pain and pain != "auto" and pain not in painpoint.LABELS:
        return _redirect(_with_notice(back, "lead_rejected", f"Not a pain point: {pain}"))
    callback_on = ""
    if callback_raw:
        try:
            callback_on = date.fromisoformat(callback_raw).isoformat()
        except ValueError:
            return _redirect(_with_notice(back, "lead_rejected", "That callback day is not a date."))

    def apply() -> str | None:
        prospect = store.get_prospect(prospect_id)
        if prospect is None:
            return None
        deal = store.get_deal(prospect_id) or {}
        # Rule 3: nothing more is recorded against a suppressed lead from here.
        if prospect.get("suppressed"):
            return "!This lead is marked Do not contact. Nothing was changed."
        said = []
        if status:
            said.append(_apply_status(prospect_id, status))
            # A callback keeps its day; any other status drops one left over.
            store.set_deal(prospect_id, callback_on=(callback_on or None) if status == "callback" else None)
            if status == "callback" and callback_on:
                said.append(f"Call back {date.fromisoformat(callback_on).strftime('%b %d')}.")
        current_owner = str(deal.get("owner") or "")
        wanted_owner = "" if owner == leads.UNOWNED else owner
        if owner and wanted_owner != current_owner:
            store.set_deal(prospect_id, owner=wanted_owner or None)
        if pain:
            wanted = None if pain == "auto" else pain
            if wanted != (deal.get("pain_override") or None):
                store.set_deal(prospect_id, pain_override=wanted)
        if note:
            store.add_deal_note(prospect_id, note, by=wanted_owner or current_owner)
            said.append("Note saved.")
        return " ".join(said) or "Nothing changed."

    detail = await asyncio.to_thread(apply)
    if detail is None:
        return Response(status_code=404, content="no such lead")
    if detail.startswith("!"):
        return _redirect(_with_notice(back, "lead_rejected", detail[1:]))
    target = _reopen(back, next_id) if go_next and next_id else back
    return _redirect(_with_notice(target, "lead_set", detail))


@router.post("/leads/{prospect_id}/status")
async def set_lead_status(prospect_id: str, request: Request, status: str = Form(...),
                          csrf: str = Form(None)) -> Response:
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app.console import leads

    back = _back(request, "/console/leads")
    if status not in leads.BY_KEY:
        return _redirect(_with_notice(back, "lead_rejected", f"Not a status: {status}"))
    detail = await asyncio.to_thread(_apply_status, prospect_id, status)
    return _redirect(_with_notice(back, "lead_set", detail))


@router.post("/leads/{prospect_id}/owner")
async def set_lead_owner(prospect_id: str, request: Request, owner: str = Form(""),
                         csrf: str = Form(None)) -> Response:
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    back = _back(request, "/console/leads")
    if owner and owner not in get_config().operators:
        return _redirect(_with_notice(back, "lead_rejected", f"Not an operator: {owner}"))
    await asyncio.to_thread(store.set_deal, prospect_id, owner=owner or None)
    return _redirect(_with_notice(back, "lead_set", f"Owner: {owner}." if owner else "Unowned."))


@router.post("/leads/{prospect_id}/pain")
async def set_lead_pain(prospect_id: str, request: Request, pain: str = Form("auto"),
                        csrf: str = Form(None)) -> Response:
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app import painpoint

    back = _back(request, "/console/leads")
    if pain != "auto" and pain not in painpoint.LABELS:
        return _redirect(_with_notice(back, "lead_rejected", f"Not a pain point: {pain}"))
    await asyncio.to_thread(store.set_deal, prospect_id,
                            pain_override=None if pain == "auto" else pain)
    said = "Pain point back to automatic." if pain == "auto" else f"Pain point: {painpoint.LABELS[pain]}."
    return _redirect(_with_notice(back, "lead_set", said))


@router.post("/leads/assign")
async def assign_leads(request: Request) -> Response:
    """One status or owner for every checked row. Same side effects per row as
    the single-row forms."""
    from app.console import leads

    form = await request.form()
    if not check_csrf(request, form.get("csrf")):
        return Response(status_code=403, content="stale form, reload the page")
    back = _back(request, "/console/leads")
    ids = [str(i) for i in form.getlist("ids") if str(i).strip()]
    status = str(form.get("status") or "")
    owner = str(form.get("owner") or "")
    if not ids:
        return _redirect(_with_notice(back, "lead_rejected", "Tick at least one lead first."))
    if status and status not in leads.BY_KEY:
        return _redirect(_with_notice(back, "lead_rejected", f"Not a status: {status}"))
    if owner and owner != leads.UNOWNED and owner not in get_config().operators:
        return _redirect(_with_notice(back, "lead_rejected", f"Not an operator: {owner}"))
    if not status and not owner:
        return _redirect(_with_notice(back, "lead_rejected", "Choose a status or an owner."))

    def apply() -> str:
        for pid in ids:
            if status:
                _apply_status(pid, status)
            if owner:
                store.set_deal(pid, owner=None if owner == leads.UNOWNED else owner)
        what = " and ".join(x for x in (
            f"status {leads.STATUS_LABELS[status]}" if status else "",
            ("no owner" if owner == leads.UNOWNED else f"owner {owner}") if owner else "") if x)
        return f"{len(ids)} lead{'s' if len(ids) != 1 else ''} set to {what}."

    detail = await asyncio.to_thread(apply)
    return _redirect(_with_notice(back, "lead_set", detail))


# ── Call lists ────────────────────────────────────────────────────────────────


def _call_list_summaries(saved: list[dict[str, Any]], rows: list[dict[str, Any]],
                         runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each saved list with its live counts, over rows already in hand."""
    from app.console import leads

    labels = {str(b["batch_id"]): leads.run_label(b) for b in runs}
    out = []
    for cl in saved:
        f = leads.Filters.from_query(cl.get("filters") or {})
        mine = leads.apply(rows, f)
        out.append({"id": cl["id"], "name": cl.get("name") or "Untitled", "describe": f.describe(labels),
                    "counts": leads.counts(mine), "total": len(mine)})
    return out


@router.get("/calllists")
async def call_lists_screen(request: Request) -> Response:
    def load() -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
        return store.all_call_lists(), _master_rows(), _soft(store.lead_list_batches, [])

    saved, rows, runs = await asyncio.to_thread(load)
    return _page(views.render_call_lists(_call_list_summaries(saved, rows, runs),
                                         csrf=csrf_token(request), notice=_notice(request)))


@router.post("/calllists")
async def create_call_list(request: Request) -> Response:
    """Save the master list's current filters under a name."""
    from app.console import leads

    form = await request.form()
    if not check_csrf(request, form.get("csrf")):
        return Response(status_code=403, content="stale form, reload the page")
    name = " ".join(str(form.get("name") or "").split())[:80]
    filters = leads.Filters.from_query(form)
    back = _back(request, "/console/leads")
    if not name:
        return _redirect(_with_notice(back, "lead_rejected", "Give the call list a name."))
    list_id = await asyncio.to_thread(store.create_call_list, name, filters.to_saved())
    return _redirect(_with_notice(f"/console/calllists/{list_id}", "lead_set", f"Saved {name}."))


async def _call_list_rows(list_id: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    def load() -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        cl = store.get_call_list(list_id)
        return cl, (_master_rows() if cl else [])
    return await asyncio.to_thread(load)


@router.get("/calllists/{list_id}")
async def call_list_screen(list_id: str, request: Request, view: str = "table",
                           tab: str = "") -> Response:
    from app.console import leads

    cl, rows = await _call_list_rows(list_id)
    if cl is None:
        return Response(status_code=404, content="no such call list")
    runs = await asyncio.to_thread(_soft, store.lead_list_batches, [])
    saved = leads.Filters.from_query(cl.get("filters") or {})
    # The search box and an owner quick-filter narrow the saved list further.
    owner = request.query_params.get("owner") or ""
    narrowed = leads.Filters(**{**saved.__dict__, "q": request.query_params.get("q") or "",
                                "owner": owner or saved.owner})
    return _page(views.render_leads(rows, filters=narrowed, view=view, tab=tab,
                                    operators=get_config().operators, call_list=cl, runs=runs,
                                    csrf=csrf_token(request), notice=_notice(request)))


@router.get("/calllists/{list_id}/export.csv")
async def export_call_list(list_id: str, request: Request, tab: str = "all") -> Response:
    from datetime import datetime, timezone

    from app.console import leads

    cl, rows = await _call_list_rows(list_id)
    if cl is None:
        return Response(status_code=404, content="no such call list")
    saved = leads.Filters.from_query(cl.get("filters") or {})
    owner = request.query_params.get("owner") or saved.owner
    f = leads.Filters(**{**saved.__dict__, "owner": owner})
    shown = leads.filter_rows(leads.apply(rows, f), tab=tab)
    name = f"{_slug(str(cl.get('name') or 'call-list'))}-{datetime.now(timezone.utc):%Y%m%d}.csv"
    return _csv_response(leads.csv_rows(shown, console_base=_console_base(request)),
                         leads.CSV_COLUMNS, name)


@router.post("/calllists/{list_id}/delete")
async def delete_call_list(list_id: str, request: Request, csrf: str = Form(None)) -> Response:
    """Deletes the saved filter only. No lead, status or owner changes."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    await asyncio.to_thread(store.delete_call_list, list_id)
    return _redirect(_with_notice("/console/calllists", "lead_set", "Call list deleted. No lead changed."))


# ── Batches ───────────────────────────────────────────────────────────────────


# Concurrent Firestore reads per call-list load. Sixteen keeps a hundred-audit
# sweep to seven rounds of round trips instead of three hundred.
READ_WORKERS = 16


def _assemble_batch(
    batch_id: str,
) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, Any]]]:
    from app.ranker import rank

    from concurrent.futures import ThreadPoolExecutor

    audits = list(store.audits_for_batch(batch_id))
    audit_ids = [a.get("audit_id") for a in audits]
    prospect_ids = list({a.get("prospect_id") for a in audits if a.get("prospect_id")})
    slugs = {a.get("audit_id"): a.get("report_slug") for a in audits}

    # Three reads per audit: the prospect, every check's status (so the page
    # can filter by check without a round trip), and the findings doc. Done
    # one after another they cost a Firestore round trip each, ninety in a
    # row for a thirty-audit sweep and five seconds on screen. Done at once
    # they cost about one. The reads go through store.* by name so a test
    # can stub them, and the pool is bounded so a hundred-audit sweep does
    # not open a hundred connections.
    with ThreadPoolExecutor(max_workers=READ_WORKERS) as pool:
        prospect_futures = {pid: pool.submit(store.get_prospect, pid) for pid in prospect_ids}
        checks_futures = {aid: pool.submit(store.audit_checks, aid) for aid in audit_ids}
        findings_futures = {aid: pool.submit(store.get_draft_findings, aid) for aid in audit_ids}
        sequences_future = pool.submit(store.sequences_for_batch, batch_id)
        defs_future = pool.submit(store.all_check_defs)
        prospects: dict[str, Any] = {pid: f.result() or {} for pid, f in prospect_futures.items()}
        checks_by_audit = {
            aid: {c.get("code"): c.get("status") for c in f.result() if c.get("code")}
            for aid, f in checks_futures.items()
        }
        findings_by_audit = {aid: f.result() for aid, f in findings_futures.items()}
        sequences = sequences_future.result()
        check_defs = sorted(
            (d for d in defs_future.result() if d.get("enabled")),
            key=lambda d: d.get("sort_order", 0),
        )

    rows, segments = [], {}
    for r in rank(audits, prospects):
        segments[r.segment or "incomplete"] = segments.get(r.segment or "incomplete", 0) + 1
        findings = findings_by_audit.get(r.audit_id)
        rows.append({
            "rank": r.rank, "audit_id": r.audit_id, "business_name": r.business_name,
            "city": r.city, "segment": r.segment, "scores": dict(r.scores),
            "phone": r.phone, "partial": r.partial,
            "incumbent_agency": r.incumbent_agency,
            "report_slug": slugs.get(r.audit_id),
            "findings_status": (findings or {}).get("status"),
            "checks": checks_by_audit.get(r.audit_id) or {},
            "prospect_id": r.prospect_id,
            "contacts": ((prospects.get(r.prospect_id) or {}).get("contacts") or [])
                        + ((prospects.get(r.prospect_id) or {}).get("hunter_contacts") or []),
            "sequence": sequences.get(r.prospect_id),
            "no_website": not (prospects.get(r.prospect_id) or {}).get("website_url"),
            "gate_override": (prospects.get(r.prospect_id) or {}).get("gate_override") == "pass",
        })
    return rows, segments, check_defs


def _excluded_for_batch(batch_id: str) -> list[dict[str, Any]] | None:
    """Prospects in this sweep's market that the sweep is not auditing.

    The dispatcher audits every "pass" and "review" prospect, so a "Needs
    review" prospect is normally on the call list, not here. What belongs
    here is anything with no audit task in this batch: the gate's "fail"
    verdicts, and any prospect a limit left out. Membership is decided by
    the task ledger rather than by gate result so the tab and the call list
    never overlap, which they did for a while.

    None when the sweep has no batch document or market, which is what a
    CLI-built batch looks like: the tab then says there is no gate record
    rather than claiming nothing was excluded.
    """
    from app.console import calllist
    from app.leases import tasks_for_batch

    batch = store.get_batch(batch_id) or {}
    market_id = batch.get("market_id")
    if not market_id:
        return None
    in_sweep = {str(t.get("prospect_id")) for t in tasks_for_batch(batch_id)}
    rows: list[dict[str, Any]] = []
    for prospect in store.prospects_for_market(market_id):
        pid = str(prospect.get("place_id") or "")
        if pid in in_sweep:
            continue
        if prospect.get("latest_batch_id") not in (None, batch_id):
            continue
        rows.append(prospect)
    return calllist.sort_excluded(rows)


@router.get("/batches")
async def batches_screen(request: Request, days: int = 14) -> Response:
    """Recent scans. The window is adjustable because a call list does not stop
    being useful on day fifteen, and the default used to hide older ones with
    no way to reach them from the screen."""
    days = max(1, min(days, 3650))
    return _page(views.render_batches(
        await asyncio.to_thread(store.batch_overview, days), days=days, notice=_notice(request)))


@router.get("/batches/{batch_id}")
async def batch_screen(batch_id: str, request: Request, tab: str = "all") -> Response:
    from app.console import calllist

    # The three loads are independent, so they run at once. The excluded
    # read is soft: a failure there costs the tab, not the page.
    (rows, segments, check_defs), overview, excluded = await asyncio.gather(
        asyncio.to_thread(_assemble_batch, batch_id),
        asyncio.to_thread(store.batch_overview),
        asyncio.to_thread(_soft, _excluded_for_batch, None, batch_id),
    )
    progress = next((b for b in overview if b["batch_id"] == batch_id), None)
    counts = calllist.tab_counts(segments, excluded=len(excluded) if excluded is not None else None)
    batch = await asyncio.to_thread(_soft, store.get_batch, None, batch_id)
    return _page(views.render_batch(batch_id, rows, segments, check_defs,
                                    is_lead_list=bool((batch or {}).get("lead_list")),
                                    csrf=csrf_token(request), progress=progress,
                                    notice=_notice(request), tab=tab, counts=counts,
                                    excluded=excluded or (), excluded_known=excluded is not None,
                                    sweep_label=("Added by hand" if batch_id == MANUAL_BATCH else
                                                 views.scan_title(progress) if progress else None)))


@router.post("/batches/{batch_id}/include")
async def include_prospects(batch_id: str, request: Request, ids: str = Form(""),
                            csrf: str = Form(None)) -> Response:
    """Audit prospects the gate turned away. A person overrode it; that is
    recorded on each prospect, and a dispatch job queues the audits so they
    appear on this call list as they finish. Nothing is contacted."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    wanted = [i.strip() for i in ids.split(",") if i.strip()][:100]
    back = f"/console/batches/{batch_id}?tab=excluded"
    if not wanted:
        return _redirect(_with_notice(back, "not_queued", "Select at least one prospect."))

    def mark() -> list[str]:
        rules = store.load_suppressions()
        kept = []
        for pid in wanted:
            prospect = store.get_prospect(pid) or {}
            if not prospect:
                continue
            if store.suppression_hit(rules, place_id=pid, domain=prospect.get("domain"),
                                     phone=prospect.get("gbp_phone"), email=prospect.get("owner_email")):
                continue
            store.set_gate_override(pid)
            kept.append(pid)
        return kept

    kept = await asyncio.to_thread(mark)
    if not kept:
        return _redirect(_with_notice(back, "not_queued",
                                      "Every selected prospect is suppressed or unknown."))
    label = f"Audit {len(kept)} excluded prospect{'s' if len(kept) != 1 else ''}"
    job_id = await asyncio.to_thread(jobs.create, jobs.KIND_DISPATCH,
                                     {"batch_id": batch_id, "prospect_ids": kept}, label=label)
    try:
        await asyncio.to_thread(publish_job, job_id, jobs.KIND_DISPATCH)
    except Exception as exc:  # noqa: BLE001 - a job nobody will run must say so
        await asyncio.to_thread(jobs.fail, job_id, f"could not queue: {exc}")
        return _redirect(_with_notice(back, "not_queued", f"The job could not be queued: {exc}"))
    return _redirect(_with_notice(
        back, "queued",
        f"{len(kept)} audit{'s' if len(kept) != 1 else ''} queued. They appear on the call list "
        f"as they finish, usually within a few minutes."))


@router.get("/batches/{batch_id}/export.csv")
async def export_batch(batch_id: str, request: Request, tab: str = "all", q: str = "",
                       check: str = "", status: str = "", ids: str = "") -> Response:
    """The call list as a spreadsheet, narrowed the way the page is.

    Same filter function as the page, so what is on screen is what downloads.
    A UTF-8 byte order mark up front so Excel reads accents; streamed row by
    row; the vocabulary is the screen's, and contact_status names no mechanism.
    """
    import csv
    import io
    from datetime import datetime, timezone

    from fastapi.responses import StreamingResponse

    from app.console import calllist

    tab = calllist.normalize_tab(tab)
    wanted = {i for i in ids.split(",") if i.strip()}
    overview = await asyncio.to_thread(store.batch_overview)
    progress = next((b for b in overview if b["batch_id"] == batch_id), None)

    if tab == "excluded":
        prospects = await asyncio.to_thread(_soft, _excluded_for_batch, None, batch_id) or []
        if q:
            needle = q.strip().lower()
            prospects = [p for p in prospects
                         if needle in f"{p.get('business_name') or ''} {p.get('city') or ''}".lower()]
        columns = calllist.CSV_EXCLUDED_COLUMNS
        records = calllist.csv_excluded_rows(prospects)
    else:
        rows, _segments, _defs = await asyncio.to_thread(_assemble_batch, batch_id)
        rows = calllist.filter_rows(rows, tab=tab, q=q, check=check, status=status)
        if wanted:
            rows = [r for r in rows if r.get("audit_id") in wanted]
        base = _report_url(request, "x")
        report_base = base[: -len("/x")] if base else ""
        scheme = request.headers.get("x-forwarded-proto") or request.url.scheme
        console_base = f"{scheme}://{_host(request) or request.url.netloc}"
        columns = calllist.CSV_COLUMNS
        records = calllist.csv_rows(rows, report_base=report_base, console_base=console_base)

    def stream():
        buf = io.StringIO()
        writer = csv.writer(buf)
        yield "\ufeff"
        writer.writerow(columns)
        yield buf.getvalue(); buf.seek(0); buf.truncate(0)
        for record in records:
            writer.writerow([record.get(c, "") for c in columns])
            yield buf.getvalue(); buf.seek(0); buf.truncate(0)

    name = calllist.csv_filename((progress or {}).get("market"), batch_id, tab,
                                 datetime.now(timezone.utc).strftime("%Y%m%d"))
    return StreamingResponse(stream(), media_type="text/csv; charset=utf-8",
                             headers={**_HTML_HEADERS,
                                      "Content-Disposition": f'attachment; filename="{name}"'})


# ── One audit, and the human decisions ────────────────────────────────────────


def _evidence_with_urls(evidence_store: Any, audit_id: str) -> list[dict[str, Any]]:
    """Evidence rows with a viewable URL attached.

    The bucket has public access prevention on, so a stored screenshot is only
    reachable through a signed URL minted per page load. Same approach the
    published report uses. A failure to sign is not fatal: the row still lists
    what was captured, it just cannot be shown inline.
    """
    rows = []
    for row in evidence_store.audit_evidence(audit_id):
        row = dict(row)
        path = row.get("gcs_path")
        if path:
            try:
                row["url"] = evidence_store.signed_url(path)
            except Exception as exc:  # noqa: BLE001 - show the row, not a crash
                row["url_error"] = f"{type(exc).__name__}: {exc}"[:120]
        rows.append(row)
    return rows


def _history_for(prospect_id: str) -> list[dict[str, Any]] | None:
    """Every finished audit of this prospect with its sweep named, or None
    when the query cannot run yet (the index is still building) so the page
    can say so instead of drawing an empty card."""
    rows = _soft(store.audits_for_prospect, None, prospect_id)
    if rows is None:
        return None
    labels: dict[str, str] = {}
    for row in rows:
        batch_id = str(row.get("batch_id") or "")
        if batch_id and batch_id not in labels:
            batch = _soft(store.get_batch, None, batch_id) or {}
            labels[batch_id] = views.scan_title({"batch_id": batch_id, "market": batch.get("label"),
                                                 "started_at": batch.get("created_at")}) \
                if batch else batch_id
            if batch_id == MANUAL_BATCH:
                labels[batch_id] = "Added by hand"
        row["sweep_label"] = labels.get(batch_id, batch_id)
    return rows


@router.get("/audits/{audit_id}")
async def audit_screen(audit_id: str, request: Request) -> Response:

    def load() -> Any:
        from app.store import evidence as evidence_store

        audit = store.get_audit(audit_id)
        if audit is None:
            return None
        audit = {"audit_id": audit_id, **audit}
        pid = str(audit.get("prospect_id"))
        return (
            audit,
            store.get_prospect(pid) or {},
            store.audit_checks(audit_id),
            {d["code"]: d for d in store.all_check_defs()},
            store.get_draft_findings(audit_id),
            _evidence_with_urls(evidence_store, audit_id),
            _soft(store.get_sequence, None, pid),
            _soft(store.touches_for, [], pid),
            _soft(store.replies_for, [], pid),
            _history_for(pid),
            _soft(store.get_email_templates, None),
            _soft(store.get_deal, None, pid),
        )

    loaded = await asyncio.to_thread(load)
    if loaded is None:
        return Response(status_code=404)
    (audit, prospect, checks, definitions, findings, evidence,
     sequence, touches, replies, history, templates, deal) = loaded
    return _page(views.render_audit(
        audit=audit, prospect=prospect, checks=checks, definitions=definitions,
        findings=findings, evidence=evidence, csrf=csrf_token(request), notice=_notice(request),
        sequence=sequence, touches=touches, replies=replies, history=history,
        report_url=_report_url(request, audit.get("report_slug")),
        signature=get_config().outreach_signature,
        sender_name=get_config().outreach_sender_name,
        templates=templates,
        mailbox=get_config().outreach_mailbox,
        quo_from=get_config().quo_from,
        deal=deal, operators=get_config().operators,
        sweep_label="Added by hand" if audit.get("batch_id") == MANUAL_BATCH else None,
    ))


@router.post("/audits/{audit_id}/approve")
async def approve_findings(audit_id: str, request: Request,
                           selected: list[int] = Form(default=[]),
                           csrf: str = Form(None)) -> Response:
    """The human selection rule 7 requires. Approving publishes nothing.

    The model ranks a pool of up to six; this is where a person decides which
    three the contractor reads. The rest become the follow-up material criteria
    section 6 asks for.
    """
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")

    try:
        await asyncio.to_thread(store.approve_report_findings, audit_id, selected)
    except ValueError as exc:
        return _redirect(_with_notice(f"/console/audits/{audit_id}", "not_approved", str(exc)))
    return _redirect(f"/console/audits/{audit_id}")


# ── Findings a person writes, and what else goes on the report ───────────────


@router.post("/audits/{audit_id}/findings/custom")
async def add_custom_finding(audit_id: str, request: Request, csrf: str = Form(None),
                             what_we_saw: str = Form(""), what_it_means: str = Form(""),
                             what_fixing_takes: str = Form("")) -> Response:
    return await _change_findings(request, csrf, audit_id, "added", lambda doc: findings_edit.add(
        doc, {"what_we_saw": what_we_saw, "what_it_means": what_it_means,
              "what_fixing_takes": what_fixing_takes}))


@router.post("/audits/{audit_id}/findings/{ordinal}/edit")
async def edit_finding(audit_id: str, ordinal: int, request: Request, csrf: str = Form(None),
                       what_we_saw: str = Form(""), what_it_means: str = Form(""),
                       what_fixing_takes: str = Form("")) -> Response:
    return await _change_findings(request, csrf, audit_id, "edited", lambda doc: findings_edit.edit(
        doc, ordinal, {"what_we_saw": what_we_saw, "what_it_means": what_it_means,
                       "what_fixing_takes": what_fixing_takes}))


@router.post("/audits/{audit_id}/findings/{ordinal}/remove")
async def remove_finding(audit_id: str, ordinal: int, request: Request, csrf: str = Form(None)) -> Response:
    return await _change_findings(request, csrf, audit_id, "removed",
                                  lambda doc: findings_edit.remove(doc, ordinal))


async def _change_findings(request: Request, csrf: str | None, audit_id: str, what: str,
                           change: Any) -> Response:
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    back = f"/console/audits/{audit_id}"

    def apply() -> tuple[str, str]:
        if store.get_audit(audit_id) is None:
            return "", ""
        try:
            pool = change(store.get_draft_findings(audit_id))
        except findings_edit.FindingRejected as exc:
            return "finding_rejected", str(exc)
        store.set_findings_pool(audit_id, pool)
        return f"finding_{what}", ""

    code, detail = await asyncio.to_thread(apply)
    if not code:
        return Response(status_code=404)
    return _redirect(_with_notice(back, code, detail) + "#findings")


@router.post("/audits/{audit_id}/report-sections")
async def set_report_sections(audit_id: str, request: Request, csrf: str = Form(None),
                              speed: str = Form(""), site_check: str = Form(""),
                              positions: str = Form(""), reach: str = Form(""),
                              rivals: str = Form(""), reviews: str = Form(""),
                              demand: str = Form(""), ai: str = Form("")) -> Response:
    """Switch the optional report sections on or off. Switching one on takes a
    snapshot of today's results; the report never changes behind it."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app.report import extras

    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    # Reads the crawl's item lists, so off the event loop. Saving is a choice:
    # from here on the page check is no longer switched on by default.
    def build() -> dict[str, Any]:
        from app.store import evidence as evidence_store

        prospect = store.get_prospect(str(audit.get("prospect_id") or "")) or {}
        checks = store.audit_checks(audit_id) if positions else []
        map_path = None
        if reach:
            # Its own copy: a later Local reach run rewrites the original.
            source = next((e.get("gcs_path") for e in evidence_store.audit_evidence(audit_id)
                           if e.get("kind") == "reach_map" and e.get("gcs_path")), None)
            if source and not ((audit.get("local_reach") or {}).get("map") or {}).get("error"):
                try:
                    map_path = evidence_store.freeze_copy(
                        source, f"snapshots/{audit_id}/reach-map-{store.utcnow():%Y%m%d%H%M%S}.png")
                except Exception as exc:  # noqa: BLE001 - the grid still goes on, without the map
                    log.warning("reach map not frozen: %s", exc)
        city, state = str(prospect.get("city") or ""), prospect.get("state")
        # The two paid lookups run only for the boxes ticked, and are cached
        # for 30 days, so saving again costs nothing.
        found_demand = found_ai = None
        if demand:
            from app.tools import demand as demand_tool
            try:
                found_demand = demand_tool.look_up(city, state)
            except demand_tool.DemandUnavailable as exc:
                log.warning("search demand not found: %s", exc)
        if ai:
            from app.tools import ai_answers
            try:
                found_ai = ai_answers.ask(city, state, name=str(prospect.get("business_name") or ""),
                                          domain=prospect.get("domain"))
            except ai_answers.AnswersUnavailable as exc:
                log.warning("ai answers not found: %s", exc)
        return extras.snapshot(audit, speed=bool(speed), site_check=bool(site_check),
                               positions=bool(positions), reach=bool(reach), rivals=bool(rivals),
                               checks=checks, city=city, reach_map_path=map_path,
                               reviews=bool(reviews), prospect=prospect, demand=found_demand, ai=found_ai)

    snap = await asyncio.to_thread(build)
    await asyncio.to_thread(store.update_audit, audit_id, {"report_extras": {
        **snap, "chosen": True, "default": False, "updated_at": store.utcnow()}})
    missing = [label for asked, key, label in ((speed, "speed", "the speed test"),
                                               (site_check, "site_check", "the page check"),
                                               (positions, "positions", "the rankings"),
                                               (reach, "reach", "the Maps grid"),
                                               (reviews, "reviews", "the review comparison"),
                                               (demand, "demand", "the search counts"),
                                               (ai, "ai", "the AI answers"))
               if asked and not snap[key]]
    if missing:
        return _redirect(_with_notice(f"/console/audits/{audit_id}", "sections_partial",
                                      f"No results yet for {' or '.join(missing)}. Run the audit or "
                                      "Local reach it needs first.")
                         + "#on-report")
    return _redirect(_with_notice(f"/console/audits/{audit_id}", "sections_saved") + "#on-report")


@router.post("/audits/{audit_id}/publish")
async def publish_report(audit_id: str, request: Request,
                         csrf: str = Form(None)) -> Response:
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")

    from app.report.publish import PublishBlocked, publish

    try:
        await asyncio.to_thread(publish, audit_id)
    except PublishBlocked as exc:
        return _redirect(_with_notice(f"/console/audits/{audit_id}", "publish_blocked", str(exc)))
    return _redirect(f"/console/audits/{audit_id}")


@router.post("/audits/{audit_id}/draft")
async def draft_one(audit_id: str, request: Request, csrf: str = Form(None)) -> Response:
    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    name = await _business_name(audit)
    return await _start(request, csrf, jobs.KIND_DRAFT,
                        {"batch_id": audit.get("batch_id"), "top": 40,
                         "only_audit_id": audit_id,
                         # The job page sends the operator back here when it
                         # finishes, not to the call list.
                         "return_to": f"/console/audits/{audit_id}#findings"},
                        f"Draft findings for {name}")


async def _business_name(audit: Mapping[str, Any]) -> str:
    prospect = await asyncio.to_thread(store.get_prospect, str(audit.get("prospect_id") or "")) or {}
    return str(prospect.get("business_name") or "this prospect")


# ── Technical audit ───────────────────────────────────────────────────────────


@router.post("/audits/{audit_id}/technical")
async def run_technical(audit_id: str, request: Request, csrf: str = Form(None)) -> Response:
    """Lighthouse afresh, then a DataForSEO crawl. A crawl takes minutes, so
    this is a job, and it comes back to the Technical section."""
    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    name = await _business_name(audit)
    return await _start(request, csrf, jobs.KIND_TECHNICAL,
                        {"audit_id": audit_id, "return_to": f"/console/audits/{audit_id}#technical"},
                        f"Technical audit for {name}")


def _site_check_by_default(audit_id: str) -> None:
    """Put the page check on the report once a crawl is in, unless a person
    chose otherwise or the report is already out. Never fatal."""
    from app.report import extras

    try:
        write = extras.default_site_check(store.get_audit(audit_id) or {})
        if write:
            store.update_audit(audit_id, write)
    except Exception as exc:  # noqa: BLE001 - the crawl result is saved either way
        log.warning("default site check not added: %s", exc)


@router.post("/audits/{audit_id}/technical/check")
async def check_technical(audit_id: str, request: Request, csrf: str = Form(None)) -> Response:
    """Read a crawl that was still running when its job ended. Starts nothing
    and spends nothing; it reads the summary of the crawl already paid for."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app.tools import onpage

    def check() -> tuple[str, str]:
        audit = store.get_audit(audit_id) or {}
        task_id = (audit.get("technical") or {}).get("task_id")
        if not task_id:
            return "technical_pending", "No crawl on record. Run the technical audit first."
        try:
            result = onpage.summary(str(task_id))
        except onpage.OnPageUnavailable as exc:
            return "technical_pending", str(exc)
        if result is None:
            return "technical_pending", "Still crawling. Try again in a minute or two."
        browser = bool((audit.get("technical") or {}).get("browser"))
        if onpage.pages_crawled(result) == 0:
            # Spends nothing here: the next Run technical audit crawls in a
            # browser, because needs_browser is now on record.
            store.update_audit(audit_id, {"technical": {
                "status": "blocked", "needs_browser": True, "finished_at": store.utcnow(),
                "error": ("Even a real browser got no pages back from this site." if browser else
                          "The site shows crawlers a robot check, so no pages came back. "
                          "Run technical audit again: it will crawl in a real browser.")}})
            return "technical_pending", "No pages came back from the crawl."
        store.update_audit(audit_id, {"technical": {**onpage.distil(result), "status": "done",
                                                    "error": None, "finished_at": store.utcnow()}})
        _site_check_by_default(audit_id)
        return "technical_done", "Crawl results are in."

    code, detail = await asyncio.to_thread(check)
    return _redirect(_with_notice(f"/console/audits/{audit_id}", code, detail) + "#technical")


@router.get("/audits/{audit_id}/technical/issue/{key}")
async def technical_issue(audit_id: str, key: str) -> Response:
    """The pages or files behind one crawl issue, as a fragment for the
    dialog. Read back from the finished crawl, which is free, and cached."""
    from app.tools import onpage

    def load() -> tuple[dict[str, Any] | None, str]:
        if key not in onpage.LABELS:
            return None, "Unknown issue."
        task_id = ((store.get_audit(audit_id) or {}).get("technical") or {}).get("task_id")
        if not task_id:
            return None, "No crawl on record. Run technical audit first."
        try:
            return onpage.cached_detail(str(task_id), key), ""
        except onpage.OnPageUnavailable as exc:
            return None, str(exc)

    found, error = await asyncio.to_thread(load)
    note = ("Pages are looked up for the first 25 files." if key == "broken_resources"
            and found and len(found.get("rows") or []) > onpage.DETAIL_PAGES_FOR else "")
    return Response(views.render_issue(found, error=error, note=note), media_type="text/html",
                    headers={"Cache-Control": "no-store"})


# ── Local reach ───────────────────────────────────────────────────────────────


@router.post("/audits/{audit_id}/reach")
async def run_reach(audit_id: str, request: Request, csrf: str = Form(None),
                    keyword: str = Form(""), size: str = Form(""), radius: str = Form(""),
                    center: str = Form("")) -> Response:
    """A grid of Maps searches around the business. Paid per point, so it runs
    only from this button, and comes back to the Local reach section."""
    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    name = await _business_name(audit)
    return await _start(request, csrf, jobs.KIND_REACH,
                        {"audit_id": audit_id, "keyword": keyword, "size": size, "radius": radius,
                         "center": center, "return_to": f"/console/audits/{audit_id}#reach"},
                        f"Local reach for {name}")


@router.post("/audits/{audit_id}/reach/map")
async def add_reach_map(audit_id: str, request: Request, csrf: str = Form(None)) -> Response:
    """Put a Google map under a finished run that has none. One Static Maps
    image; the searches already paid for are reused, none is run again."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app.job_runner import _reach_map

    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    back = f"/console/audits/{audit_id}"
    run = audit.get("local_reach") or {}
    center = run.get("center") or {}
    if run.get("status") != "done" or not run.get("points") or center.get("lat") is None:
        return _redirect(_with_notice(back, "reach_map_failed", "No finished run to draw a map for.") + "#reach")
    async def quiet(line: str) -> None:  # the error comes back in the record
        return None

    record = await _reach_map(str(audit.get("prospect_id") or ""), audit_id,
                              (float(center["lat"]), float(center["lng"])), run["points"], quiet)
    await asyncio.to_thread(store.update_audit, audit_id, {"local_reach": {"map": record}})
    if record.get("error"):
        return _redirect(_with_notice(back, "reach_map_failed", record["error"]) + "#reach")
    return _redirect(_with_notice(back, "reach_map_done") + "#reach")


# ── Screenshots ───────────────────────────────────────────────────────────────

SCREENSHOT_MAX_BYTES = 10 * 1024 * 1024
# Checked against the file's own first bytes, not the name or the browser's
# claim: an upload is stored and then shown on a public report.
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"))


def _image_type(data: bytes) -> str | None:
    for magic, mime in _IMAGE_MAGIC:
        if data.startswith(magic):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@router.post("/audits/{audit_id}/screenshot/retake")
async def retake_screenshot(audit_id: str, request: Request, mode: str = Form("full"),
                            csrf: str = Form(None)) -> Response:
    """Queue a fresh mobile screenshot of the homepage. A render takes longer
    than a page request may, so it runs as a job and comes back here."""
    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    name = await _business_name(audit)
    return await _start(request, csrf, jobs.KIND_SCREENSHOT,
                        {"audit_id": audit_id, "mode": "viewport" if mode == "viewport" else "full",
                         "return_to": f"/console/audits/{audit_id}#evidence"},
                        f"Retake screenshot for {name}")


@router.post("/audits/{audit_id}/screenshot/upload")
async def upload_screenshot(audit_id: str, request: Request, file: UploadFile = File(...),
                            csrf: str = Form(None)) -> Response:
    """Replace the audit's screenshot with one a person took. PNG, JPEG or
    WebP, at most 10 MB. On a published report it replaces that one too."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    back = f"/console/audits/{audit_id}"
    data = await file.read(SCREENSHOT_MAX_BYTES + 1)
    if len(data) > SCREENSHOT_MAX_BYTES:
        return _redirect(_with_notice(back, "screenshot_rejected", "The file is over 10 MB.") + "#evidence")
    mime = _image_type(data)
    if not mime:
        return _redirect(_with_notice(back, "screenshot_rejected",
                                      "That file is not a PNG, JPEG or WebP image.") + "#evidence")

    def save() -> str:
        from app.store import evidence as evidence_store

        audit = store.get_audit(audit_id)
        if audit is None:
            return "missing"
        evidence_store.replace_screenshot(str(audit.get("prospect_id") or ""), audit_id, data,
                                          content_type=mime, source="uploaded",
                                          report_slug=audit.get("report_slug"))
        return "on the published report too" if audit.get("report_slug") else "saved"

    outcome = await asyncio.to_thread(save)
    if outcome == "missing":
        return Response(status_code=404)
    detail = f"{len(data) // 1024} KB, {outcome}."
    return _redirect(_with_notice(back, "screenshot_replaced", detail) + "#evidence")


@router.post("/audits/{audit_id}/reaudit")
async def reaudit(audit_id: str, request: Request, csrf: str = Form(None)) -> Response:
    audit = await asyncio.to_thread(store.get_audit, audit_id)
    if audit is None:
        return Response(status_code=404)
    return await _start(request, csrf, jobs.KIND_AUDIT,
                        {"place_id": audit.get("prospect_id"),
                         "batch_id": audit.get("batch_id") or "manual"},
                        "Re-audit")


# ── The outreach ledger ───────────────────────────────────────────────────────


@router.post("/outreach/{prospect_id}/log-touch")
async def log_touch(prospect_id: str, request: Request, audit_id: str = Form(None),
                    csrf: str = Form(None)) -> Response:
    """Record a touch a human already sent by hand.

    This does not send anything and cannot: there is no mail client in this
    process. It moves the sequence clock, which criteria section 6 defines and
    which nothing else can observe while rule 4 stands.

    Suppression is checked first, because logging a touch is an outreach action
    and rule 3 admits no exceptions.
    """
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")

    from app import outreach

    def record() -> str | None:
        prospect = store.get_prospect(prospect_id) or {}
        hit = store.suppression_hit(
            store.load_suppressions(),
            place_id=prospect_id,
            domain=prospect.get("domain"),
            phone=prospect.get("gbp_phone"),
            email=prospect.get("owner_email"),
        )
        if hit:
            return f"This prospect is suppressed ({hit})."

        row = store.get_sequence(prospect_id)
        if row:
            seq = outreach.Sequence.from_dict(row)
        else:
            pool = len(((store.get_draft_findings(audit_id) or {}) if audit_id
                        else {}).get("findings") or [])
            seq = outreach.open_sequence(
                prospect_id, audit_id=audit_id,
                max_touches=outreach.touches_supported(pool) or 1,
            )
        if not seq.is_open:
            return "This outreach sequence is finished."

        sent_at = store.utcnow()
        advanced = outreach.advance(seq, sent_at=sent_at)
        store.add_touch(prospect_id, {
            "ordinal": advanced.touch_count,
            "sent_at": sent_at,
            "audit_id": audit_id or seq.audit_id,
            "channel": "email",
            "logged_via": "console",
        })
        store.save_sequence(advanced)
        return None

    blocked = await asyncio.to_thread(record)
    back = _back(request, "/console/batches")
    target = _with_notice(back, "not_recorded", blocked) if blocked else back
    if back.startswith("/console/audits/"):
        target += "#outreach"
    return _redirect(target)


# ── Email templates ───────────────────────────────────────────────────────────


@router.get("/templates")
async def templates_screen(request: Request) -> Response:
    saved = await asyncio.to_thread(_soft, store.get_email_templates, None)
    return _page(views.render_templates(saved, csrf=csrf_token(request), notice=_notice(request)))


@router.post("/templates")
async def save_templates(request: Request, csrf: str = Form(None)) -> Response:
    """Validate and store the four templates. Sends nothing; the next draft
    on every prospect page picks these up."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app import outreach_templates as tpl

    form = await request.form()
    templates = tpl.normalise({k: str(v) for k, v in form.items()})
    problems = tpl.all_problems(templates)
    if problems:
        return _redirect(_with_notice("/console/templates", "templates_rejected",
                                      " ".join(problems)))
    await asyncio.to_thread(store.save_email_templates, templates)
    return _redirect(_with_notice("/console/templates", "templates_saved", ""))


# ── Sending ───────────────────────────────────────────────────────────────────


def _send_checks(prospect_id: str, prospect: Mapping[str, Any], to: str) -> str | None:
    """Everything that must be true before a byte leaves. Suppression first
    (rule 3), then the address, then the daily cap. A sentence when blocked."""
    from datetime import datetime, timezone

    hit = store.suppression_hit(
        store.load_suppressions(),
        place_id=prospect_id,
        domain=prospect.get("domain"),
        phone=prospect.get("gbp_phone"),
        email=to or prospect.get("owner_email"),
    )
    if hit:
        return f"This prospect is suppressed ({hit})."
    if not to or "@" not in to or any(c in to for c in " ,;"):
        return "The To field needs one email address."
    cap = get_config().outreach_daily_cap
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if store.daily_sends(today) >= cap:
        return (f"The daily limit of {cap} emails has been reached. It resets at midnight UTC "
                "(OUTREACH_DAILY_CAP).")
    return None


@router.post("/outreach/{prospect_id}/send")
async def send_email(prospect_id: str, request: Request, audit_id: str = Form(None),
                     to: str = Form(""), subject: str = Form(""), body: str = Form(""),
                     csrf: str = Form(None)) -> Response:
    """Send the one email on the form, now, from the operator's mailbox.

    This is the one place in the package that sends. It runs only when a
    person has pressed Send on this message after reading it, which the form's
    confirm restates. In order: CSRF, suppression, the address, the daily cap,
    the sequence state, the copy checks (internal vocabulary, forbidden
    dashes, unknown variables), then one call to gmail.send_message, then the
    ledger. A failure at any step sends nothing and says why.
    """
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")

    from app import outreach
    from app import outreach_templates as tpl
    from app.copy_rules import sanitize
    from app.report.data import forbidden_terms_in
    from app.tools import gmail

    to = (to or "").strip()

    def send() -> tuple[str | None, str]:
        prospect = store.get_prospect(prospect_id) or {}
        blocked = _send_checks(prospect_id, prospect, to)
        if blocked:
            return blocked, ""

        row = store.get_sequence(prospect_id)
        findings_doc = store.get_draft_findings(audit_id) if audit_id else None
        if row:
            seq = outreach.Sequence.from_dict(row)
        else:
            pool = len((findings_doc or {}).get("findings") or [])
            seq = outreach.open_sequence(prospect_id, audit_id=audit_id,
                                         max_touches=outreach.touches_supported(pool) or 1)
        if not seq.is_open:
            return "This outreach sequence is finished.", ""
        ordinal = seq.touch_count + 1

        cfg = get_config()
        values = tpl.values_for(ordinal=ordinal, prospect=prospect,
                                report_url=_report_url(request, (store.get_audit(audit_id) or {}).get("report_slug")) if audit_id else "",
                                findings_doc=findings_doc, sender_name=cfg.outreach_sender_name,
                                signature=cfg.outreach_signature)
        subj, unknown_s = tpl.render(tpl.clean(subject), values)
        text, unknown_b = tpl.render(tpl.clean(body), values)
        unknown = unknown_s + [u for u in unknown_b if u not in unknown_s]
        if unknown:
            return ("Not a variable: " + ", ".join("{{" + u + "}}" for u in unknown)
                    + ". Fix or remove it."), ""
        subj = " ".join(subj.split())
        text, _ = sanitize(text)
        if not subj or not text.strip():
            return "The subject and body cannot be empty.", ""
        leaked = forbidden_terms_in(subj + " " + text)
        if leaked:
            return ("The email names internal vocabulary a contractor should never read: "
                    + ", ".join(leaked) + ". Edit it and try again."), ""

        earlier = store.touches_for(prospect_id)
        first = next((t for t in earlier if t.get("thread_id")), None)
        try:
            sent = gmail.send_message(
                to=to, subject=subj, body=text,
                thread_id=(first or {}).get("thread_id") if ordinal > 1 else None,
                in_reply_to=(first or {}).get("rfc_message_id") if ordinal > 1 else None,
                logo_url=cfg.outreach_logo_url,
            )
        except gmail.GmailUnavailable as exc:
            return f"The mailbox is not connected: {exc}", ""

        sent_at = store.utcnow()
        advanced = outreach.advance(seq, sent_at=sent_at)
        store.add_touch(prospect_id, {
            "ordinal": advanced.touch_count,
            "sent_at": sent_at,
            "audit_id": audit_id or seq.audit_id,
            "channel": "email",
            "logged_via": "console",
            "sent_via": "console",
            "to": to,
            "subject": subj,
            "body": text,
            "message_id": sent.message_id,
            "thread_id": sent.thread_id,
        })
        store.save_sequence(advanced)
        from datetime import datetime, timezone
        store.bump_daily_sends(datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        return None, f"Email {advanced.touch_count} of {advanced.max_touches} to {to}."

    blocked, detail = await asyncio.to_thread(send)
    back = _back(request, f"/console/audits/{audit_id}" if audit_id else "/console/batches")
    target = _with_notice(back, "not_sent" if blocked else "sent", blocked or detail)
    if back.startswith("/console/audits/"):
        target += "#outreach"
    return _redirect(target)


# ── Quo: contacts and texts ───────────────────────────────────────────────────


@router.post("/outreach/{prospect_id}/quo-contact")
async def add_quo_contact(prospect_id: str, request: Request, audit_id: str = Form(None),
                          csrf: str = Form(None)) -> Response:
    """Create (or reuse) the Quo contact for this prospect. Sends nothing."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")
    from app.tools import quo

    def add() -> str | None:
        prospect = store.get_prospect(prospect_id) or {}
        hit = store.suppression_hit(store.load_suppressions(), place_id=prospect_id,
                                    domain=prospect.get("domain"), phone=prospect.get("gbp_phone"),
                                    email=prospect.get("owner_email"))
        if hit:
            return f"This prospect is suppressed ({hit})."
        slug = (store.get_audit(audit_id) or {}).get("report_slug") if audit_id else None
        try:
            contact_id = quo.ensure_contact(
                {**prospect, "place_id": prospect_id},
                report_url=_report_url(request, slug) or "",
                console_url=f"{str(request.base_url).rstrip('/')}/console/audits/{audit_id}" if audit_id else "")
        except (quo.QuoUnavailable, ValueError) as exc:
            return str(exc)
        store.set_quo_contact(prospect_id, contact_id,
                              quo.e164_of(prospect.get("gbp_phone") or prospect.get("phone")))
        return None

    blocked = await asyncio.to_thread(add)
    back = _back(request, f"/console/audits/{audit_id}" if audit_id else "/console/batches")
    target = _with_notice(back, "quo_failed" if blocked else "quo_added", blocked or "")
    return _redirect(target + "#text" if back.startswith("/console/audits/") else target)


@router.post("/outreach/{prospect_id}/text")
async def send_text(prospect_id: str, request: Request, audit_id: str = Form(None),
                    to: str = Form(""), body: str = Form(""), csrf: str = Form(None)) -> Response:
    """Send the one text on the form, now, from the operator's Quo number.

    The only place that texts. Same discipline as the email route: a person
    pressed Send on this message after reading it. In order: CSRF,
    suppression (the number in +1 form too), the number, the daily text
    cap, unknown variables, internal vocabulary, the length, then one call
    to quo.send_text, then the ledger. A text is recorded as its own touch
    and does not advance the email schedule.
    """
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")

    from datetime import datetime, timezone

    from app import outreach_templates as tpl
    from app.copy_rules import sanitize
    from app.report.data import forbidden_terms_in
    from app.tools import quo

    def send() -> tuple[str | None, str]:
        prospect = store.get_prospect(prospect_id) or {}
        number = quo.e164_of(to)
        if not number:
            return "The To field needs one phone number.", ""
        rules = store.load_suppressions()
        hit = (store.suppression_hit(rules, place_id=prospect_id, domain=prospect.get("domain"),
                                     phone=prospect.get("gbp_phone"), email=prospect.get("owner_email"))
               or store.suppression_hit(rules, phone=number))
        if hit:
            return f"This prospect is suppressed ({hit}).", ""
        cfg = get_config()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if store.daily_texts(today) >= cfg.outreach_text_daily_cap:
            return (f"The daily limit of {cfg.outreach_text_daily_cap} texts has been reached. "
                    "It resets at midnight UTC (OUTREACH_TEXT_DAILY_CAP)."), ""
        findings_doc = store.get_draft_findings(audit_id) if audit_id else None
        slug = (store.get_audit(audit_id) or {}).get("report_slug") if audit_id else None
        values = tpl.values_for(ordinal=1, prospect=prospect, report_url=_report_url(request, slug) or "",
                                findings_doc=findings_doc, sender_name=cfg.outreach_sender_name,
                                signature=cfg.outreach_signature)
        text, unknown = tpl.render(tpl.clean(body), values)
        if unknown:
            return "Not a variable: " + ", ".join("{{" + u + "}}" for u in unknown) + ". Fix or remove it.", ""
        text, _ = sanitize(" ".join(text.split()))
        if not text:
            return "The text is empty.", ""
        leaked = forbidden_terms_in(text)
        if leaked:
            return ("The text names internal vocabulary a contractor should never read: "
                    + ", ".join(leaked) + ". Edit it and try again."), ""
        if len(text) > tpl.TEXT_CAP:
            return f"The text is {len(text)} characters; the limit is {tpl.TEXT_CAP}.", ""
        try:
            sent = quo.send_text(to=number, content=text)
        except (quo.QuoUnavailable, ValueError) as exc:
            return f"Quo did not send it: {exc}", ""
        sent_at = store.utcnow()
        store.add_touch(prospect_id, {
            "channel": "sms", "sent_at": sent_at, "audit_id": audit_id, "logged_via": "console",
            "sent_via": "console", "to": number, "body": text,
            "message_id": sent.message_id, "resource_id": sent.message_id,
            "conversation_id": sent.conversation_id,
            # Quo's answer at send time (queued or sent). The delivered or
            # failed webhook for this message id overwrites it.
            "delivery_status": sent.status or "queued",
        })
        if not store.get_sequence(prospect_id):
            pool = len((findings_doc or {}).get("findings") or [])
            from app import outreach
            store.save_sequence(outreach.open_sequence(prospect_id, audit_id=audit_id,
                                                       max_touches=outreach.touches_supported(pool) or 1))
        store.bump_daily_texts(today)
        return None, f"Text to {number}. Delivery shows under Activity once the carrier reports it."

    blocked, detail = await asyncio.to_thread(send)
    back = _back(request, f"/console/audits/{audit_id}" if audit_id else "/console/batches")
    target = _with_notice(back, "text_not_sent" if blocked else "text_sent", blocked or detail)
    return _redirect(target + "#text" if back.startswith("/console/audits/") else target)


# ── Suppression ───────────────────────────────────────────────────────────────


@router.post("/suppress")
async def suppress(request: Request, value: str = Form(...),
                   match_type: str = Form("place_id"), reason: str = Form("requested"),
                   csrf: str = Form(None)) -> Response:
    """Permanent and immediate, per the outreach rules. No undo here on purpose."""
    if not check_csrf(request, csrf):
        return Response(status_code=403, content="stale form, reload the page")

    def apply() -> None:
        store.add_suppression(match_type, value, reason)
        if match_type == "place_id":
            store.mark_suppressed(value, reason)

    await asyncio.to_thread(apply)
    return _redirect("/console")
