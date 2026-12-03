"""The master list: every prospect any sweep turned up, and where each stands.

Two things describe a lead, and they are kept apart on purpose:

  status  what a person decided, set by hand: the calling pipeline from New
          through No answer, Callback, Call booked, to Won or Not interested.
  email   what the ledger shows (sends, replies, the sequence), derived and
          never set. It sits beside the status as context.

Plus an owner (one of the configured operators) and a primary pain point,
derived from the audit unless a person overrides it (app/painpoint.py).

Call lists are saved filters over these rows (app/console/calllists.py).
Pure functions over plain rows, so the whole view is testable without a store.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping, Sequence

from app import outreach, painpoint
from app.scoring import SEGMENT_PRIORITY, UNSEGMENTED_PRIORITY
from app.tools.phones import parse_phone


@dataclass(frozen=True)
class Status:
    key: str
    label: str
    pill: str            # the console's pill kinds: ok, warn, bad, dim, tint, info, running
    stops_email: bool = False   # choosing it closes any open email sequence


STATUSES: tuple[Status, ...] = (
    Status("new", "New", "dim"),
    Status("no_answer", "No answer", "warn"),
    Status("left_voicemail", "Left voicemail", "warn"),
    Status("callback", "Callback", "info"),
    Status("call_booked", "Call booked", "running", stops_email=True),
    Status("proposal_sent", "Proposal sent", "running", stops_email=True),
    Status("won", "Won", "ok", stops_email=True),
    Status("not_interested", "Not interested", "bad", stops_email=True),
    Status("do_not_contact", "Do not contact", "bad", stops_email=True),
)
BY_KEY = {s.key: s for s in STATUSES}
STATUS_LABELS = {s.key: s.label for s in STATUSES}
STOPS_EMAIL = frozenset(s.key for s in STATUSES if s.stops_email)
FINISHED = frozenset({"won", "not_interested", "do_not_contact"})
DEFAULT_STATUS = "new"

# The hand-set deal stage this replaced. Read until the backfill retires it.
LEGACY_STAGE = {"call_booked": "call_booked", "proposal_sent": "proposal_sent",
                "won": "won", "lost": "not_interested"}

TABS: tuple[tuple[str, str], ...] = (("action", "Needs action"), ("all", "All")) + tuple(
    (s.key, s.label) for s in STATUSES)


@dataclass(frozen=True)
class EmailStage:
    key: str
    label: str
    pill: str


EMAIL_STAGES = {e.key: e for e in (
    EmailStage("not_contacted", "Not contacted", "dim"),
    EmailStage("in_sequence", "In sequence", "tint"),
    EmailStage("replied", "Replied", "info"),
    EmailStage("closed", "Closed", "dim"),
)}

_CHANNEL_WORD = {"email": "Email", "sms": "Text", "call": "Call"}
_CHANNEL_ICON = {"email": "mail", "sms": "message", "call": "phone"}
_EPOCH = datetime.min.replace(tzinfo=timezone.utc)

# Callback days are the operators' days, not UTC's: a callback set for the
# 5th is due on the morning of the 5th on the Front Range.
try:
    from zoneinfo import ZoneInfo
    LOCAL_TZ: Any = ZoneInfo("America/Denver")
except Exception:  # noqa: BLE001 - no tz database on this machine; UTC is close enough
    LOCAL_TZ = timezone.utc

# How hard a row pulls at the top of a list. Lower sorts first.
URGENT_CALLBACK, URGENT_OUTCOME, URGENT_OTHER, NOT_URGENT = 0, 1, 2, 3


def _when(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _stamp(value: Any) -> str:
    when = _when(value)
    return when.strftime("%b %d") if when else ""


def _day(value: Any) -> Any:
    """A stored YYYY-MM-DD as a date, or None."""
    from datetime import date

    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def market_label(market_id: str) -> str:
    """colorado-springs -> Colorado Springs. The id is the market's name, slugged."""
    return " ".join(w.capitalize() for w in market_id.replace("-", " ").split())


def gated_in(prospect: Mapping[str, Any]) -> bool:
    """Through the fit gate, by verdict or by a person's override."""
    return (prospect.get("gate_result") in ("pass", "review")
            or prospect.get("gate_override") == "pass")


def status_of(deal: Mapping[str, Any], prospect: Mapping[str, Any]) -> str:
    if prospect.get("suppressed"):
        return "do_not_contact"
    status = str(deal.get("status") or "")
    if status in BY_KEY:
        return status
    return LEGACY_STAGE.get(str(deal.get("stage") or ""), DEFAULT_STATUS)


def home_audit(prospect_id: str, sequence: Mapping[str, Any] | None,
               audits: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The audit a lead's row links to: the one its outreach runs on, else its
    most recently published report, else its most recent scored audit. A
    prospect audited in two sweeps has two audits; the lead has one home."""
    mine = [a for a in audits if str(a.get("prospect_id")) == prospect_id]
    if sequence and sequence.get("audit_id"):
        for a in mine:
            if a.get("audit_id") == sequence["audit_id"]:
                return a
    published = [a for a in mine if a.get("report_slug")]
    if published:
        return max(published, key=lambda a: _when(a.get("published_at")) or _EPOCH)
    if mine:
        return max(mine, key=lambda a: _when(a.get("finished_at")) or _EPOCH)
    return None


def build(*, audits: Sequence[Mapping[str, Any]], sequences: Iterable[Mapping[str, Any]],
          prospects: Mapping[str, Mapping[str, Any]],
          touches: Iterable[tuple[str, Mapping[str, Any]]],
          replies: Iterable[tuple[str, Mapping[str, Any]]],
          deals: Mapping[str, Mapping[str, Any]], now: datetime | None = None) -> list[dict[str, Any]]:
    """One row per prospect: every one a sweep found, plus anyone audited or
    contacted. Rows the fit gate excluded are kept and marked; the filters
    hide them unless asked."""
    now = now or datetime.now(timezone.utc)
    seq_by = {str(s.get("prospect_id")): s for s in sequences if s.get("prospect_id")}
    touches_by: dict[str, list[Mapping[str, Any]]] = {}
    for pid, t in touches:
        touches_by.setdefault(pid, []).append(t)
    replies_by: dict[str, list[Mapping[str, Any]]] = {}
    for pid, r in replies:
        replies_by.setdefault(pid, []).append(r)
    audits_by: dict[str, list[Mapping[str, Any]]] = {}
    for a in audits:
        if a.get("prospect_id"):
            audits_by.setdefault(str(a["prospect_id"]), []).append(a)

    ids = set(prospects) | set(audits_by) | {p for p, rows in touches_by.items() if rows} | set(seq_by)
    rows = []
    for pid in sorted(ids):
        seq = seq_by.get(pid)
        rows.append(_row(pid, prospects.get(pid) or {}, seq,
                         home_audit(pid, seq, audits_by.get(pid, [])),
                         touches_by.get(pid, []), replies_by.get(pid, []), deals.get(pid) or {}, now))
    rows.sort(key=_order)
    return rows


def one(prospect_id: str, *, prospect: Mapping[str, Any], audits: Sequence[Mapping[str, Any]],
        sequence: Mapping[str, Any] | None, touches: Sequence[Mapping[str, Any]],
        replies: Sequence[Mapping[str, Any]], deal: Mapping[str, Any] | None,
        now: datetime | None = None) -> dict[str, Any]:
    """The same row the list shows, for one lead: what the call panel opens on."""
    now = now or datetime.now(timezone.utc)
    return _row(prospect_id, prospect, sequence, home_audit(prospect_id, sequence, audits),
                list(touches), list(replies), deal or {}, now)


def _clock(value: Any) -> str:
    when = _when(value)
    if not when:
        return ""
    local = when.astimezone(LOCAL_TZ)
    return f"{local.strftime('%b %d')}, {local.strftime('%I:%M %p').lstrip('0')}"


def _minutes(seconds: Any) -> str:
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds} sec" if seconds else ""
    return f"{round(seconds / 60)} min"


def history(touches: Sequence[Mapping[str, Any]], replies: Sequence[Mapping[str, Any]],
            deal: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """Everything that happened with a lead, newest first: calls as Quo
    reported them (with its summary and next steps), texts, emails, replies,
    the notes a person wrote, and each status change. Nothing is inferred; a
    call nobody summarised shows its length and nothing more."""
    deal = deal or {}
    events: list[tuple[datetime, dict[str, Any]]] = []
    for t in touches:
        when = _when(t.get("sent_at")) or _EPOCH
        channel = str(t.get("channel") or "email")
        incoming = (t.get("direction") or "outgoing") == "incoming"
        lines: list[str] = []
        if channel == "call":
            length = _minutes(t.get("duration"))
            if t.get("answered", True):
                title = ("They called" if incoming else "Call") + (f", {length}" if length else "")
            else:
                title = "Missed their call" if incoming else "Call, no answer"
            lines += [str(x) for x in t.get("summary") or [] if x]
            lines += [f"Next: {x}" for x in t.get("next_steps") or [] if x]
            icon = "phone"
        elif channel == "sms":
            title, icon = "Text sent", "message"
            body = " ".join(str(t.get("body") or "").split())
            if body:
                lines.append(body[:200])
        else:
            title = f"Email {t['ordinal']} sent" if t.get("ordinal") else "Email sent"
            icon = "mail"
        events.append((when, {"kind": channel, "icon": icon, "title": title, "lines": lines,
                              "when": _clock(when) if when != _EPOCH else "", "link": str(t.get("link") or "")}))
    for r in replies:
        when = _when(r.get("received_at")) or _EPOCH
        label = outreach.INTENT_LABELS.get(str(r.get("intent") or ""), "Reply")
        excerpt = " ".join(str(r.get("excerpt") or "").split())
        channel = "text" if r.get("channel") == "sms" else "email"
        events.append((when, {"kind": "reply", "icon": "reply", "title": f"They replied by {channel}: {label}",
                              "lines": [excerpt[:200]] if excerpt else [],
                              "when": _clock(when) if when != _EPOCH else "", "link": str(r.get("link") or "")}))
    for n in deal.get("notes") or []:
        if isinstance(n, Mapping) and n.get("text"):
            when = _when(n.get("at")) or _EPOCH
            events.append((when, {"kind": "note", "icon": "pen", "title": "Note", "lines": [str(n["text"])],
                                  "when": _clock(when) if when != _EPOCH else "", "link": ""}))
    for h in deal.get("history") or []:
        if isinstance(h, Mapping) and h.get("field") == "status" and h.get("value") in STATUS_LABELS:
            when = _when(h.get("at")) or _EPOCH
            source = " (set from the unanswered call)" if h.get("by") == "quo" else ""
            events.append((when, {"kind": "status", "icon": "check",
                                  "title": f"Status: {STATUS_LABELS[h['value']]}{source}", "lines": [],
                                  "when": _clock(when) if when != _EPOCH else "", "link": ""}))
    events.sort(key=lambda e: e[0], reverse=True)
    return [e for _, e in events]


def _email_stage(prospect: Mapping[str, Any], seq: outreach.Sequence | None,
                 outgoing: list, last_reply: Mapping[str, Any] | None) -> tuple[str, str]:
    intent = str((last_reply or {}).get("intent") or "")
    if last_reply is not None:
        if intent == outreach.NOT_INTERESTED:
            return "closed", "Not interested"
        return "replied", ""  # the reply's own pill says which kind
    if outgoing:
        if seq and seq.status == outreach.CLOSED:
            return "closed", seq.closed_reason or "Sequence finished"
        return "in_sequence", ""
    return "not_contacted", ""


def _row(pid: str, prospect: Mapping[str, Any], sequence: Mapping[str, Any] | None,
         audit: Mapping[str, Any] | None, touches: list[Mapping[str, Any]],
         replies: list[Mapping[str, Any]], deal: Mapping[str, Any], now: datetime) -> dict[str, Any]:
    seq = outreach.Sequence.from_dict(sequence) if sequence else None
    outgoing = [t for t in touches if (t.get("direction") or "outgoing") != "incoming"]
    last_touch = max(outgoing, key=lambda t: _when(t.get("sent_at")) or now, default=None)
    last_reply = max(replies, key=lambda r: _when(r.get("received_at")) or now, default=None)

    status = BY_KEY[status_of(deal, prospect)]
    email_key, email_detail = _email_stage(prospect, seq, outgoing, last_reply)
    email = EMAIL_STAGES[email_key]

    # A call they picked up, placed after the status last moved, is a
    # conversation nobody has recorded the result of yet.
    status_at = _when(deal.get("status_at")) or _when(deal.get("updated_at")) or _EPOCH
    picked_up = [t for t in outgoing if t.get("channel") == "call" and t.get("answered")
                 and (_when(t.get("sent_at")) or _EPOCH) > status_at]
    needs_outcome = bool(picked_up) and status.key not in FINISHED

    callback_on = _day(deal.get("callback_on")) if status.key == "callback" else None
    today = now.astimezone(LOCAL_TZ).date()
    callback_due = status.key == "callback" and (callback_on is None or callback_on <= today)

    # ── next step: the one thing to do, if anything ──────────────────────
    nxt, attention, urgency = "", False, NOT_URGENT
    published = bool(audit and audit.get("report_slug"))
    if status.key in FINISHED:
        nxt = ""
    elif needs_outcome:
        nxt, attention, urgency = "Log the call outcome", True, URGENT_OUTCOME
    elif status.key in ("call_booked", "proposal_sent"):
        nxt = "Follow up by hand"
    elif status.key == "callback" and callback_due:
        nxt, attention, urgency = ("Call back today" if callback_on else "Call them back"), True, URGENT_CALLBACK
    elif status.key == "callback":
        nxt = f"Call back {callback_on.strftime('%b %d')}"
    elif seq and seq.status == outreach.WAITING:
        nxt, attention = f"Needs you: {outreach.park_reason(seq)}", True
    elif email_key == "replied":
        nxt, attention = "Reply came in: set the status once you talk", True
    elif seq and seq.is_open and seq.next_due_at is not None:
        n = seq.touch_count + 1
        if seq.due(now):
            nxt, attention = f"Email {n} of {seq.max_touches} due now", True
        else:
            nxt = f"Email {n} of {seq.max_touches} due {_stamp(seq.next_due_at)}"
    elif email_key == "not_contacted" and published:
        nxt, attention = "Call, or send email 1", True
    elif email_key == "not_contacted" and audit:
        nxt = "Ready to call"
    elif email_key == "not_contacted":
        nxt = "Not audited yet"
    if attention and urgency == NOT_URGENT:
        urgency = URGENT_OTHER

    channel = str((last_touch or {}).get("channel") or "email")
    last = None
    if last_touch is not None:
        words = _CHANNEL_WORD.get(channel, "Email")
        if channel == "email" and last_touch.get("ordinal"):
            words += f" {last_touch['ordinal']}"
        elif channel == "call" and last_touch.get("answered") is False:
            words += ", no answer"
        last = {"text": f"{words} · {_stamp(last_touch.get('sent_at'))}".strip(" ·"),
                "icon": _CHANNEL_ICON.get(channel, "mail"), "when": _when(last_touch.get("sent_at"))}

    reply = None
    if last_reply is not None:
        intent = str(last_reply.get("intent") or "")
        excerpt = " ".join(str(last_reply.get("excerpt") or "").split())
        reply = {"label": outreach.INTENT_LABELS.get(intent, "Reply"),
                 "kind": "ok" if intent == outreach.INTERESTED else "bad" if intent == outreach.NOT_INTERESTED else "info",
                 "excerpt": excerpt[:90] + ("..." if len(excerpt) > 90 else ""),
                 "when": _stamp(last_reply.get("received_at"))}

    raw_phone = str(prospect.get("gbp_phone") or "")
    parsed_phone = parse_phone(raw_phone) if raw_phone else None
    pain, overridden = painpoint.effective((audit or {}).get("pain_point"), deal.get("pain_override"))
    scores = (audit or {}).get("scores") or {}
    segment = (audit or {}).get("segment")
    market_id = str(prospect.get("market_id") or "")
    return {
        "prospect_id": pid,
        "audit_id": str((audit or {}).get("audit_id") or prospect.get("latest_audit_id") or ""),
        "name": str(prospect.get("business_name") or "Unknown business"),
        "city": str(prospect.get("city") or ""),
        "market_id": market_id, "market": market_label(market_id) if market_id else "",
        # The number as people read it, and what a tel: link dials: the +1
        # form whenever the number parses, whatever Google's formatting was.
        "phone": parsed_phone.national if parsed_phone else raw_phone,
        "tel": str(prospect.get("phone_e164") or (parsed_phone.e164 if parsed_phone else raw_phone)),
        "maps_uri": str(prospect.get("maps_uri") or ""),
        "website": str(prospect.get("website_url") or ""),
        "segment": segment,
        "scores": scores,
        "total": scores.get("total"),
        "audited": audit is not None,
        "published": published,
        "gated_in": gated_in(prospect) or audit is not None or bool(outgoing),
        "suppressed": bool(prospect.get("suppressed")),
        # The city runs that found this prospect. Empty means an earlier
        # sweep found it, before lead lists existed.
        "lead_lists": [str(b) for b in prospect.get("lead_lists") or []],
        "status": status.key, "status_label": status.label, "status_pill": status.pill,
        "owner": str(deal.get("owner") or ""),
        "callback_on": callback_on.isoformat() if callback_on else "",
        "callback_label": callback_on.strftime("%b %d") if callback_on else "",
        "callback_due": callback_due, "needs_outcome": needs_outcome,
        # New, audited, and nothing in the way: the pool to call from.
        "ready": (status.key == "new" and audit is not None and not needs_outcome
                  and not prospect.get("suppressed")),
        "note": _latest_note(deal),
        "pain": pain or "", "pain_label": painpoint.SHORT.get(pain or "", ""),
        "pain_overridden": overridden, "pain_choice": pain if overridden else "auto",
        "email": email.key, "email_label": email.label, "email_pill": email.pill,
        "email_detail": email_detail,
        "next": nxt, "attention": attention, "urgency": urgency, "last": last, "reply": reply,
        "emails_sent": seq.touch_count if seq else 0,
        "sort_last": (last or {}).get("when") or _EPOCH,
    }


def _latest_note(deal: Mapping[str, Any]) -> str:
    notes = [n for n in deal.get("notes") or [] if isinstance(n, Mapping) and n.get("text")]
    if not notes:
        return ""
    return str(max(notes, key=lambda n: _when(n.get("at")) or _EPOCH)["text"])


def _order(row: Mapping[str, Any]) -> tuple:
    """Callbacks due first, then calls with no outcome recorded, then anything
    else needing action; then the pipeline, furthest along first, with
    finished leads last; then the ranker's order, best call first: segment
    priority, the leakiest Booked, the most Found."""
    keys = [s.key for s in STATUSES]
    position = 99 if row["status"] in FINISHED else -keys.index(row["status"])
    scores = row.get("scores") or {}
    booked = scores.get("booked")
    found = scores.get("found")
    return (row["urgency"], position,
            SEGMENT_PRIORITY.get(row.get("segment") or "", UNSEGMENTED_PRIORITY),
            booked if booked is not None else 999, -(found or 0), row["name"].lower())


# ── Filters ───────────────────────────────────────────────────────────────────
# One set of filters, shared by the master list's query string, a saved call
# list, and the CSV export, so what you see is what you save and download.

FILTER_KEYS = ("run", "market", "pain", "status", "owner", "segment")
UNOWNED = "none"


@dataclass(frozen=True)
class Filters:
    markets: tuple[str, ...] = ()
    pains: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    owner: str = ""                 # a name, UNOWNED, or "" for anyone
    segments: tuple[str, ...] = ()
    runs: tuple[str, ...] = ()      # city runs (lead lists), by batch id
    include_excluded: bool = False  # rows the fit gate ruled out
    include_earlier: bool = False   # prospects only an earlier sweep found
    q: str = ""

    @classmethod
    def from_query(cls, params: Mapping[str, Any]) -> "Filters":
        """From a query string or a saved list. Accepts one value or many."""
        def many(key: str) -> tuple[str, ...]:
            if hasattr(params, "getlist"):   # a query string: ?pain=phone&pain=website
                values = params.getlist(key)
            else:                            # a saved list: lists, or one value
                raw = params.get(key)
                values = raw if isinstance(raw, (list, tuple)) else [raw] if raw else []
            out: list[str] = []
            for v in values:
                out += [p.strip() for p in str(v).split(",") if p.strip()]
            return tuple(dict.fromkeys(out))

        def flag(key: str) -> bool:
            return str(params.get(key) or "") in ("1", "true", "on", "True")

        return cls(markets=many("market"), pains=many("pain"),
                   statuses=tuple(s for s in many("status") if s in BY_KEY),
                   owner=str(params.get("owner") or "").strip(), segments=many("segment"),
                   runs=many("run"), include_excluded=flag("excluded"), include_earlier=flag("earlier"),
                   q=str(params.get("q") or "").strip())

    def to_saved(self) -> dict[str, Any]:
        """What a call list stores. The search box is not part of a list."""
        return {"market": list(self.markets), "pain": list(self.pains),
                "status": list(self.statuses), "owner": self.owner,
                "segment": list(self.segments), "run": list(self.runs),
                "excluded": self.include_excluded, "earlier": self.include_earlier}

    def to_query(self) -> dict[str, str]:
        out = {"market": ",".join(self.markets), "pain": ",".join(self.pains),
               "status": ",".join(self.statuses), "owner": self.owner,
               "segment": ",".join(self.segments), "run": ",".join(self.runs),
               "excluded": "1" if self.include_excluded else "",
               "earlier": "1" if self.include_earlier else "", "q": self.q}
        return {k: v for k, v in out.items() if v}

    @property
    def empty(self) -> bool:
        return not (self.markets or self.pains or self.statuses or self.owner
                    or self.segments or self.runs or self.include_excluded or self.include_earlier)

    def describe(self, run_labels: Mapping[str, str] | None = None) -> str:
        """A plain line for a call list's subtitle."""
        parts = []
        if self.runs:
            labels = run_labels or {}
            parts.append(", ".join(labels.get(r, "one city run") for r in self.runs))
        if self.markets:
            parts.append(", ".join(market_label(m) for m in self.markets))
        if self.pains:
            parts.append(" or ".join(painpoint.LABELS.get(p, "Unknown pain") for p in self.pains))
        if self.statuses:
            parts.append(" or ".join(STATUS_LABELS[s] for s in self.statuses))
        if self.segments:
            parts.append(" or ".join(self.segments))
        if self.owner:
            parts.append("Unowned" if self.owner == UNOWNED else f"Owner: {self.owner}")
        if self.include_earlier:
            parts.append("with earlier sweeps")
        return " · ".join(parts) or "Every lead"


def apply(rows: Sequence[Mapping[str, Any]], f: Filters) -> list[Mapping[str, Any]]:
    """Narrow by everything except the tab. Do-not-contact rows only show when
    that status is asked for."""
    out = []
    for r in rows:
        if f.runs:
            if not set(f.runs) & set(r["lead_lists"]):
                continue
        elif not f.include_earlier and not r["lead_lists"]:
            continue
        if not f.include_excluded and not r["gated_in"]:
            continue
        if r["status"] == "do_not_contact" and "do_not_contact" not in f.statuses:
            continue
        if f.markets and r["market_id"] not in f.markets:
            continue
        if f.pains and (r["pain"] or "unknown") not in f.pains:
            continue
        if f.statuses and r["status"] not in f.statuses:
            continue
        if f.owner and (r["owner"] or UNOWNED) != f.owner:
            continue
        if f.segments and (r["segment"] or "incomplete") not in f.segments:
            continue
        out.append(r)
    needle = f.q.lower()
    if needle:
        out = [r for r in out if needle in r["name"].lower() or needle in r["city"].lower()
               or needle in r["market"].lower()]
    return out


def counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    out = {"all": sum(1 for r in rows if r["status"] != "do_not_contact"),
           "action": sum(1 for r in rows if r["attention"]),
           "callbacks_due": sum(1 for r in rows if r["callback_due"]),
           "needs_outcome": sum(1 for r in rows if r["needs_outcome"]),
           "ready": sum(1 for r in rows if r["ready"])}
    for s in STATUSES:
        out[s.key] = sum(1 for r in rows if r["status"] == s.key)
    return out


def filter_rows(rows: Sequence[Mapping[str, Any]], *, tab: str = "all", q: str = "") -> list[Mapping[str, Any]]:
    """The tab, over rows apply() already narrowed."""
    out = list(rows)
    if tab == "action":
        out = [r for r in out if r["attention"]]
    elif tab in BY_KEY:
        out = [r for r in out if r["status"] == tab]
    else:
        out = [r for r in out if r["status"] != "do_not_contact"]
    needle = q.strip().lower()
    if needle:
        out = [r for r in out if needle in r["name"].lower() or needle in r["city"].lower()]
    return out


def columns(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The board: one column per status, every one shown even when empty, so
    the pipeline keeps its shape."""
    return [{"key": s.key, "label": s.label, "pill": s.pill,
             "rows": [r for r in rows if r["status"] == s.key]} for s in STATUSES]


def run_label(batch: Mapping[str, Any]) -> str:
    """Pueblo, CO · Dec 02"""
    when = _stamp(batch.get("created_at"))
    market = str(batch.get("market") or "City run")
    if market.islower():   # typed as "trinidad"; read it as a place name
        market = market.title()
    return " · ".join(x for x in (market, when) if x)


def options(rows: Sequence[Mapping[str, Any]], operators: Sequence[str],
            runs: Sequence[Mapping[str, Any]] = ()) -> dict[str, list[tuple[str, str]]]:
    """What each filter can pick from, out of the rows that exist."""
    markets = sorted({r["market_id"] for r in rows if r["market_id"]})
    segments = ("Leaky Bucket", "Invisible Pro", "Both Broken", "Dialed", "incomplete")
    return {
        "run": [(str(b["batch_id"]), run_label(b)) for b in runs],
        "market": [(m, market_label(m)) for m in markets],
        "pain": [(painpoint.PHONE, painpoint.LABELS[painpoint.PHONE]),
                 (painpoint.WEBSITE, painpoint.LABELS[painpoint.WEBSITE]), ("unknown", "Not known yet")],
        "status": [(s.key, s.label) for s in STATUSES],
        "owner": [(o, o) for o in operators] + [(UNOWNED, "Unowned")],
        "segment": [(s, "Incomplete" if s == "incomplete" else s) for s in segments],
    }


# ── CSV ───────────────────────────────────────────────────────────────────────

CSV_COLUMNS = ("prospect", "market", "city", "phone", "website", "status", "owner", "pain",
               "segment", "found", "chosen", "booked", "total", "email_stage", "last_contact",
               "next_step", "audit_url")


def csv_rows(rows: Iterable[Mapping[str, Any]], *, console_base: str) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        scores = r.get("scores") or {}
        out.append({
            "prospect": r["name"], "market": r["market"], "city": r["city"], "phone": r["phone"],
            "website": r["website"], "status": r["status_label"], "owner": r["owner"],
            "pain": painpoint.LABELS.get(r["pain"], ""),
            "segment": r["segment"] or ("Incomplete" if r["audited"] else ""),
            "found": scores.get("found", ""), "chosen": scores.get("chosen", ""),
            "booked": scores.get("booked", ""), "total": scores.get("total", ""),
            "email_stage": r["email_label"], "last_contact": (r["last"] or {}).get("text", ""),
            "next_step": r["next"],
            "audit_url": f"{console_base}/console/audits/{r['audit_id']}" if r["audit_id"] else "",
        })
    return out
