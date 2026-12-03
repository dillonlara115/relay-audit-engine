"""Console HTML. Pure functions from plain data to a page.

Screens render through Jinja templates in ./templates, one base layout and one
file per screen. Inside a template the HTML helpers arrive wrapped as Markup,
so nothing is marked safe by hand and everything else is escaped exactly once.
"""

from __future__ import annotations

import functools
import html as html_escape
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from markupsafe import Markup

from app.console.auth import LOGIN_PATH


# Segment chips, validated with the palette validator: worst adjacent pair CVD
# delta E 12.8, normal vision 15.4. Identity is never colour alone, every chip
# carries its label.
#
# Re-measured against the lighter field. Every dot improved, and Leaky Bucket's
# orange went from 2.67:1 on the old beige, which was under the 3:1 floor for
# a non-text component, to 3.05:1 on the field and 3.32:1 on a white panel.
# Lightening the page fixed a contrast failure that had been sitting there.
SEGMENT_COLORS = {
    "Leaky Bucket": "#F25C1F",
    "Invisible Pro": "#1F6BF2",
    "Both Broken": "#6B4FA0",
    "Dialed": "#2E7D4F",
    "incomplete": "#7A746C",
}

# Text colour and tint for each segment chip, checked by the palette tests at
# 4.5:1. The swatch dot keeps SEGMENT_COLORS; the words sit on the tint.
SEGMENT_TEXT = {
    "Leaky Bucket": ("#B0400E", "#FDEBE4"),
    "Invisible Pro": ("#1A56C4", "#E6EEFD"),
    "Both Broken": ("#5B3F92", "#EFEAF7"),
    "Dialed": ("#25683F", "#E3F1E8"),
    "incomplete": ("#5d564d", "#EEEBE6"),
}

# Every text-on-surface pair the console uses. The tests hold each to AA.
PALETTE = {
    "asphalt": "#16120E", "ember": "#B0400E", "ink2": "#5d564d",
    "field": "#F7F5F2", "panel": "#ffffff", "chalk": "#ECE6DC",
    "orange": "#F25C1F", "line": "#E6E2DC",
}
PILL_COLORS = {
    "ok": ("#1E5F3A", "#E3F1E8"),
    "warn": ("#7A4A00", "#FBEBD0"),
    "bad": ("#8d2f16", "#F9E3DC"),
    "dim": ("#5d564d", "#EEEBE6"),
    "tint": ("#B0400E", "#FDEBE4"),
    "info": ("#1A56C4", "#E6EEFD"),
    "running": ("#16120E", "#F25C1F"),
}


TEMPLATES = Path(__file__).parent / "templates"

# Every screen renders through one base layout. The stylesheet is handed to
# the templates as an already-marked string rather than included as a
# template, so Jinja never has to parse a sheet full of braces.
_env = Environment(
    loader=FileSystemLoader(str(TEMPLATES)),
    autoescape=select_autoescape(["html", "svg"], default=True),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)
_env.filters["mon_d"] = lambda dt: dt.strftime("%b %d") if dt else ""


STYLES = TEMPLATES.parent.parent / "styles" / "console.css"
BUILT_CSS = TEMPLATES.parent.parent / "static" / "console.css"


def theme_css() -> str:
    """The stylesheet source: the daisyUI theme and the component rules.
    The palette tests read it from here; pages link the built file."""
    return STYLES.read_text(encoding="utf-8")


@functools.lru_cache(maxsize=1)
def css_href() -> str:
    """The built sheet's URL with a content hash, so a deploy never pairs
    new templates with a browser's cached old sheet."""
    import hashlib

    digest = hashlib.sha256(BUILT_CSS.read_bytes()).hexdigest()[:10] if BUILT_CSS.exists() else "0"
    return f"/static/console.css?v={digest}"


# One vocabulary for the rail: Overview, Sweeps, Jobs. Icon names are sprite
# symbol ids without the i- prefix.
NAV_GROUPS = [
    ("Work", [("/console", "overview", "Today", "home"),
              ("/console/calllists", "calllists", "Call lists", "phone"),
              ("/console/leads", "leads", "Master list", "user")]),
    ("Prospecting", [("/console/leadlists", "leadlists", "Lead lists", "pin"),
                     ("/console/add", "add", "Add a roofer", "building")]),
    ("Setup", [("/console/templates", "templates", "Email templates", "mail"),
               ("/console/batches", "batches", "Sweeps", "list"),
               ("/console/jobs", "jobs", "Jobs", "activity")]),
]

# Older call sites still say active="console" or "dashboard".
_ACTIVE_ALIASES = {"console": "overview", "dashboard": "overview"}


def _markup(fn: Any) -> Any:
    @functools.wraps(fn)
    def wrapped(*args: Any, **kwargs: Any) -> Markup:
        return Markup(fn(*args, **kwargs))
    return wrapped


# A notice is a headline chosen by code plus a detail chosen by the caller.
# Both ride the query string on a redirect, because Firebase Hosting forwards
# only the session cookie and a cookie flash would never arrive. The headline
# is fixed per code so a crafted link cannot invent one; the detail is capped
# and escaped like any other string.
NOTICES = {
    "not_approved": "Findings not approved.",
    "publish_blocked": "Report not published.",
    "not_recorded": "Nothing was recorded.",
    "reaudit_queued": "Re-audit queued.",
    "sent": "Email sent.",
    "not_sent": "Email not sent.",
    "text_sent": "Text sent.",
    "text_not_sent": "Text not sent.",
    "lead_set": "Lead updated.",
    "hunter_done": "Hunter search finished.",
    "screenshot_replaced": "Screenshot replaced.",
    "technical_done": "Technical audit updated.",
    "technical_pending": "Technical audit not ready.",
    "finding_added": "Finding added.",
    "finding_edited": "Finding updated.",
    "finding_removed": "Finding removed.",
    "finding_rejected": "Finding not saved.",
    "sections_saved": "Report sections saved.",
    "sections_partial": "Report sections saved, with a gap.",
    "reach_map_done": "Map added.",
    "reach_map_failed": "Map not added.",
    "screenshot_rejected": "Screenshot not replaced.",
    "hunter_failed": "Hunter search did not run.",
    "lead_rejected": "Nothing changed.",
    "quo_added": "Added to Quo.",
    "quo_failed": "Not added to Quo.",
    "queued": "Audits queued.",
    "not_queued": "Nothing was queued.",
    "templates_saved": "Templates saved.",
    "templates_rejected": "Templates not saved.",
}
NOTICE_DETAIL_CAP = 200


def notice_from(code: str | None, detail: str | None) -> tuple[str, str] | None:
    headline = NOTICES.get(code or "")
    if not headline:
        return None
    return headline, (detail or "")[:NOTICE_DETAIL_CAP]


def icon(name: str) -> Markup:
    return Markup(f'<svg class="ic" aria-hidden="true"><use href="#i-{esc(name)}"></use></svg>')



def _tag_titles():
    from app.console import calllist
    return calllist.TAG_TITLES

def _render(template: str, **ctx: Any) -> str:
    """Render one screen with the shared context every template expects."""
    ctx.setdefault("css_href", css_href())
    ctx.setdefault("badges", {})
    ctx.setdefault("nav_groups", NAV_GROUPS)
    ctx.setdefault("csrf", None)
    ctx.setdefault("script", Markup(""))
    ctx.setdefault("body_attrs", Markup(""))
    ctx.setdefault("notice", None)
    _register_globals()
    active = ctx.get("active", "overview")
    ctx["active"] = _ACTIVE_ALIASES.get(active, active)
    return _env.get_template(template).render(**ctx)


def _register_globals() -> None:
    """Helpers build HTML with esc() inside them. Templates get them wrapped as
    Markup so autoescape leaves the result alone; the Python callers still
    on shell() get plain str, because str + Markup escapes the str and a
    screen that concatenates its body would lose its own tags.
    Registered as environment globals, not just context: a macro imported
    from another file does not see the caller's context, and the Outreach
    card is one. Idempotent, so every render, and a fragment rendered on its
    own, can afford to call it."""
    _env.globals.setdefault("icon", icon)
    _env.globals.setdefault("tag_titles", _tag_titles())
    for name in ("csrf_field", "status_pill", "chip", "tiles", "progress_bar",
                 "scan_label", "score_headers", "score_legend", "contact_cell",
                 "outreach_cell"):
        _env.globals.setdefault(name, _markup(globals()[name]))


def esc(value: Any) -> str:
    return html_escape.escape(str(value if value is not None else ""))


# Runs on every console page. A slow redirect after a sweep or dispatch left
# the button live, and a second click started a second identical job, spending
# real Places or Vertex quota twice. Disabling on submit does not cancel the
# submission in flight, only a second one; a form can still opt out with
# data-no-guard for the rare case where re-submitting is intentional (there is
# none yet, the escape hatch is here so one is not forced to fight this).
_SUBMIT_GUARD = """<script>
(function () {
  document.addEventListener('submit', function (e) {
    var form = e.target;
    if (form.hasAttribute('data-no-guard')) return;
    var button = form.querySelector('button[type="submit"], button:not([type])');
    if (!button || button.disabled) return;
    button.disabled = true;
    button.dataset.label = button.textContent;
    button.textContent = button.dataset.loading || 'Working\u2026';
  });
})();
</script>"""


_TABLE = re.compile(r"<table\b.*?</table>", re.S)


def _wrap_tables(body: str) -> str:
    """Every table scrolls inside its own box instead of taking the page with
    it. One point of application so no render function has to remember it."""
    return _TABLE.sub(lambda m: f'<div class="table-wrap">{m.group(0)}</div>', body)


def shell(title: str, body: str, *, active: str = "console", script: str = "",
          notice: tuple[str, str] | None = None) -> str:
    """Wrapper for screens not yet on their own template.

    The body is trusted HTML the caller built, wrapped the way the old shell
    did it. Each screen leaves this behind as it gets a template.
    """
    return _render("base.html", title=title, body=Markup(_wrap_tables(body)),
                   active=active, script=Markup(script), notice=notice)


def csrf_field(token: str) -> str:
    return f'<input type="hidden" name="csrf" value="{esc(token)}">'


def chip(segment: str | None) -> str:
    name = segment or "incomplete"
    color = SEGMENT_COLORS.get(name, SEGMENT_COLORS["incomplete"])
    text, tint = SEGMENT_TEXT.get(name, SEGMENT_TEXT["incomplete"])
    label = "Incomplete" if name == "incomplete" else name
    return (f'<span class="chip" style="color:{text};background:{tint}">'
            f'<i style="background:{color}"></i>{esc(label)}</span>')


def progress_bar(done: int, total: int) -> str:
    """A bar that turns green at 100%, so a glance across the scans table
    tells 'finished' from 'still running' without reading the numbers."""
    pct = int((done / total) * 100) if total else 0
    complete = " done" if total and done >= total else ""
    return (f'<progress class="bar{complete}" value="{pct}" max="100" '
            f'aria-label="{pct} percent"></progress>')


def scan_label(batch: Mapping[str, Any]) -> str:
    """'Colorado Springs &middot; Aug 26' when we know the metro and the
    start date, the raw scan id otherwise. A batch built without a sweep
    behind it (the CLI, a smoke test) has neither on record, and the id is
    still there, just no longer the only thing to look at."""
    batch_id = batch.get("batch_id", "")
    market = batch.get("market")
    started = batch.get("started_at")
    if market and started:
        return (f'{esc(market)} <span class="muted">&middot; '
                f'{esc(started.strftime("%b %d"))}</span>')
    if market:
        return esc(market)
    return esc(batch_id)


def scan_title(batch: Mapping[str, Any]) -> str:
    """scan_label without the markup: for a breadcrumb, a <title>, a table
    cell the template escapes. 'Fort Collins, Sep 16', or the market, or the id."""
    market = batch.get("market")
    started = batch.get("started_at")
    if market and started:
        return f"{market}, {started.strftime('%b %d')}"
    return str(market or batch.get("batch_id", ""))


def tiles(pairs: Sequence[tuple[str, Any]]) -> str:
    return '<div class="kpis tiles">' + "".join(
        f'<div class="kpi tile"><div class="n">{esc(n)}</div><div class="l">{esc(l)}</div></div>'
        for l, n in pairs
    ) + "</div>"


SCORE_TITLES = {
    "F": "Found: can a homeowner searching for a roofer find this company at all? Scored out of 30.",
    "C": "Chosen: once they find it, does the company look like a safe choice? Scored out of 30.",
    "B": "Booked: if someone wants to hire them, can they actually get through? Scored out of 40.",
}

SCORE_SUBS = {"F": "found", "C": "chosen", "B": "booked"}

SCORE_SORT_KEYS = {"F": "found", "C": "chosen", "B": "booked"}


def score_headers() -> str:
    """Three compact columns, each with a plain sub-label and a fuller
    explanation on hover. Click to sort."""
    return "".join(
        f'<th data-sort="{SCORE_SORT_KEYS[key]}"><abbr title="{esc(title)}">{key}</abbr>'
        f'<span class="sub">{esc(SCORE_SUBS[key])}</span></th>'
        for key, title in SCORE_TITLES.items()
    )


def score_legend(open_by_default: bool = False) -> str:
    """What the three numbers mean, written for someone who has never read the
    spec. Sits next to every table that shows them."""
    return f"""<div class="legend collapse collapse-arrow">
  <input type="checkbox" aria-label="What the scores mean"{' checked' if open_by_default else ''}>
  <div class="collapse-title">What the scores mean</div>
  <div class="collapse-content inner">
    <p>Think of a homeowner whose roof is leaking. They go through three steps,
    and each prospect is scored out of 100 on how well it handles them.</p>
    <h4>Found, out of 30: can they be found at all?</h4>
    <p>Do they show up on Google with a healthy profile and recent reviews? Is
    the phone number on their site the same one on Google? Do they have pages
    for the towns they serve?</p>
    <h4>Chosen, out of 30: do they look like a safe choice?</h4>
    <p>Does the site work properly on a phone? Does it load quickly? Is the
    phone number easy to find and tap? Do they show real reviews, a warranty,
    proof they are licensed and insured?</p>
    <h4>Booked, out of 40: can a customer actually get through?</h4>
    <p>Can someone book a time online, or do they have to wait for a call back?
    Does the contact form actually work? If a call is missed, does anything
    follow up? This is worth the most because it is where jobs quietly go
    missing, and it is the part nobody else checks.</p>
    <h4>Segments</h4>
    <p>{chip("Leaky Bucket")} Easy to find, but leads slip away. The best call
    on the list: they already have customers trying to reach them, and the fix
    is quick.</p>
    <p>{chip("Invisible Pro")} Ready to take work, but nobody finds them. Sell
    them visibility.</p>
    <p>{chip("Both Broken")} Weak on both sides. A bigger project, slower to
    close.</p>
    <p>{chip("Dialed")} Doing well already. Not a prospect, but worth asking who
    else they know.</p>
    <p>{chip("incomplete")} We could not finish checking them, usually because
    the site blocked us or a form only opens in a popup. We do not guess.</p>
    <h4>Tags</h4>
    <p><span class="tag warn">Partial</span> {esc(_tag_titles()["Partial"])}</p>
    <p><span class="tag">Agency</span> {esc(_tag_titles()["Agency"])}</p>
  </div>
</div>"""


_STATUS_BADGE = {"running": "badge-primary", "done": "badge-success", "failed": "badge-error",
                 "queued": "badge-ghost"}


def status_pill(status: str) -> str:
    kind = _STATUS_BADGE.get(status, "badge-ghost")
    return (f'<span class="badge badge-soft {kind} font-display font-bold status {esc(status)}">'
            f'{esc(status)}</span>')


_CONTACT_TAG = {"valid": "ok", "risky": "warn", "invalid": "bad", "unknown": "dim"}

# What the operator is told, not what the checker measured. "Shared mailbox" is
# the consequence; "role address" is the mechanism.
_CONTACT_LABEL = {
    "valid": "good", "risky": "check first", "invalid": "bad", "unknown": "unchecked",
}


def render_templates(templates: Mapping[str, Any] | None, *, csrf: str,
                     notice: tuple[str, str] | None = None) -> str:
    """The four emails as the operator has written them, with the variables
    that can go in. Saving validates; nothing here sends or renders a real
    prospect, that happens on the prospect page."""
    from app import outreach_templates as tpl

    rows = []
    for n, row in enumerate(tpl.sequence_of(templates), start=1):
        rows.append({"n": n, "subject": row["subject"], "body": row["body"],
                     "when": {1: "Day 0, with the report link and its three findings",
                              2: "Day 3, one held-back finding",
                              3: "Day 7, one held-back finding",
                              4: "Day 14, one held-back finding, then the sequence closes"}[n]})
    return _render("templates.html", title="Email templates", active="templates", csrf=csrf,
                   notice=notice, rows=rows, variables=list(tpl.VARIABLES.items()),
                   menu=variable_menu(), saved=bool(templates),
                   text_body=tpl.text_template(templates), text_cap=tpl.TEXT_CAP)


def render_login(*, next_path: str = "/console", error: str | None = None) -> str:
    """The password prompt.

    Deliberately says nothing about what is behind it. Whoever is looking at
    this either knows already or has no business finding out, and the same page
    answers a trimmed report URL as answers a bookmark to the call list. So it
    renders on the bare shell: no sprite, no nav, no wordmark, and the
    stylesheet it links is checked for the same words by a test.
    """
    return _env.get_template("login.html").render(
        css_href=css_href(), next_path=next_path, error=error, login_path=LOGIN_PATH)


def contact_cell(contacts: Sequence[Mapping[str, Any]]) -> str:
    """The best address we found, or an honest blank.

    A prospect with no address is not a failure and is not styled like one. It
    is a prospect whose site does not publish one, which is a thing to go and
    find by hand.
    """
    usable = [c for c in contacts if c.get("status") in ("valid", "risky", "unknown")]
    if not usable:
        return '<span class="muted">none found</span>'
    first = usable[0]
    status = str(first.get("status") or "unknown")
    extra = f'<br><span class="muted">+{len(usable) - 1} more</span>' if len(usable) > 1 else ""
    via = ' <span class="muted text-sm">via Hunter</span>' if first.get("source") == "hunter" else ""
    return (f'<span class="mail">{esc(first.get("email"))}</span> '
            f'<span class="tag {_CONTACT_TAG.get(status, "dim")}">'
            f'{esc(_CONTACT_LABEL.get(status, status))}</span>{via}{extra}')


# Pill kind to daisyUI badge, as in _components.html. One vocabulary.
_PILL_BADGE = {"ok": "badge-success", "warn": "badge-warning", "bad": "badge-error",
               "dim": "badge-ghost", "tint": "badge-secondary", "info": "badge-info",
               "running": "badge-primary"}


def outreach_cell(sequence: Mapping[str, Any] | None, *, prospect_id: str,
                  audit_id: str | None, csrf: str, can_start: bool) -> str:
    """Where this prospect sits in the four-email sequence, as a pill.

    A pill and a link, never a form. The call list is for reading state; the
    prospect page is where Compose email and Mark as sent live, with the
    explanation around them. The old button here read as a send action and
    was clicked as one. `csrf` stays in the signature for the callers that
    pass it and is not used.
    """
    from app import outreach

    href = f"/console/audits/{esc(audit_id or '')}#outreach"

    def pill(kind: str, text: str) -> str:
        # The same soft badge the pill macro draws, as a link.
        return f'<a class="badge badge-soft {_PILL_BADGE.get(kind, "badge-ghost")} pill {kind}" href="{href}">{esc(text)}</a>'

    if not sequence:
        return pill("tint", "Due: first email") if can_start else pill("dim", "Not started")
    seq = outreach.Sequence.from_dict(sequence)
    if seq.status == outreach.CLOSED:
        reason = outreach.INTENT_LABELS.get(seq.last_intent or "") or seq.closed_reason or "finished"
        return pill("dim", f"Closed: {reason}")
    if seq.status == outreach.WAITING:
        return pill("warn", f"Waiting: {outreach.park_reason(seq)}")
    if seq.touch_count == 0:
        return pill("tint", "Due: first email") if can_start else pill("dim", "Not started")
    label = f"{seq.touch_count} of {seq.max_touches} sent"
    if seq.due():
        return pill("warn", f"Due today, {label}")
    if seq.next_due_at:
        label += f", next {seq.next_due_at.strftime('%b %d')}"
    return pill("tint", label)


CALL_NEXT = 8   # rows on Today before "more on the master list"


def render_today(*, csrf: str, active_jobs: Sequence[Mapping[str, Any]] = (),
                 rows: Sequence[Mapping[str, Any]] = (), call_lists: Sequence[Mapping[str, Any]] = (),
                 operators: Sequence[str] = (), owner: str = "",
                 notice: tuple[str, str] | None = None) -> str:
    """Today: who to call next, and where the call lists stand. The rows are
    the master list's, so the order here is the order there."""
    from urllib.parse import urlencode

    from app.console import leads

    owner = owner if owner in operators else ""
    mine = leads.apply(rows, leads.Filters(owner=owner))
    counts = leads.counts(mine)

    def on_list(**params: str) -> str:
        query = {**params, **({"owner": owner} if owner else {})}
        return "/console/leads" + (f"?{urlencode(query)}" if query else "")

    tiles = [
        ("Callbacks due", counts["callbacks_due"], "today or overdue", on_list(status="callback")),
        ("Calls to log", counts["needs_outcome"], "picked up, no outcome yet", on_list(tab="action")),
        ("Ready to call", counts["ready"], "new and audited", on_list(status="new", tab="all")),
        ("Calls booked", counts["call_booked"], "follow up by hand", on_list(status="call_booked", tab="all")),
    ]
    queue = [r for r in mine if r["attention"] or r["ready"]]
    owner_links = [("Everyone", "/console", not owner)]
    owner_links += [(o, f"/console?{urlencode({'owner': o})}", owner == o) for o in operators]
    jobs_vm = [{
        "job_id": j.get("job_id"), "label": j.get("label") or j.get("kind") or "",
        "status": j.get("status", ""),
        "latest": (j.get("log") or [{}])[-1].get("line", ""),
    } for j in active_jobs]
    if not rows:
        empty_note = "No leads yet. Run a city and the roofers worth calling land here."
    elif owner:
        empty_note = f"Nothing waiting on {owner}. Pick up leads from a call list or the master list."
    else:
        empty_note = "Nothing waiting. Every lead has an outcome, or is not audited yet."
    return _render("overview.html", title="Today", active="overview", csrf=csrf,
                   badges={"jobs": len(active_jobs)} if active_jobs else {},
                   tiles=tiles, call_next=queue[:CALL_NEXT], more=max(0, len(queue) - CALL_NEXT),
                   more_href=on_list(tab="all"), call_lists=list(call_lists), owner_links=owner_links,
                   jobs=jobs_vm, empty_note=empty_note, pain_pill=PAIN_PILL, notice=notice)


def render_add(*, q: str, matches: Sequence[Mapping[str, Any]], error: str, csrf: str,
               maps: bool = False, notice: tuple[str, str] | None = None) -> str:
    """Look up one roofer by name and town, then pick the right listing."""
    rows = []
    for m in matches:
        r = m["record"]
        rows.append({
            "place_id": r.place_id, "name": r.business_name,
            "address": r.address or (f"Serves {r.city}{', ' + r.state if r.state else ''} (no street address on the listing)"
                                     if r.city else "No address on the listing"),
            "website": r.website_url or "", "domain": r.domain or "",
            "rating": r.rating, "reviews": r.review_count, "maps_uri": r.maps_uri or "",
            "phone": r.gbp_phone or "",
            "closed": r.business_status not in (None, "OPERATIONAL"),
            "audit_id": m.get("audit_id") or "", "suppressed": bool(m.get("suppressed")),
        })
    from urllib.parse import urlencode

    return _render("add.html", title="Add a roofer", active="add", csrf=csrf, notice=notice,
                   q=q, rows=rows, error=error, maps=maps,
                   maps_href=f"/console/add?{urlencode({'q': q, 'maps': 1})}")


def render_job(job: Mapping[str, Any], *, csrf: str,
               notice: tuple[str, str] | None = None) -> str:
    """One job: live status, the streamed log, and the one next step."""
    status = job.get("status", "queued")
    result = job.get("result") or {}
    job_id = str(job.get("job_id") or "")
    params = job.get("params") or {}
    # A job started from one prospect's page goes back to that page. Only an
    # internal console path is honored: this lands in a redirect.
    return_to = str(params.get("return_to") or "")
    if not (return_to.startswith("/console/") and "//" not in return_to):
        return_to = ""
    followup = None
    if status == "done" and return_to:
        followup = "return"
    elif status == "done" and result.get("batch_id"):
        followup = "sweep" if job.get("kind") == "sweep" else "batch"
        if followup == "sweep" and result.get("dispatch_job_id"):
            followup = "chained"   # a city run already queued its audits
        elif followup == "sweep" and result.get("lead_list"):
            followup = "lead_list"
    vm = {
        "job_id": job_id,
        "label": job.get("label") or job.get("kind") or "",
        "status": status,
        "lines": "\n".join(entry.get("line", "") for entry in (job.get("log") or [])),
        "error": job.get("error") or "",
        "answer": result.get("answer") or "",
        "followup": followup,
        "eligible": result.get("eligible", 0),
        "batch_id": result.get("batch_id") or "",
        "dispatch_job_id": result.get("dispatch_job_id") or "",
        "market_id": result.get("market_id") or "",
        "market": (job.get("params") or {}).get("market") or "",
        "return_to": return_to,
    }
    live = status in ("queued", "running")
    script = _env.get_template("_scripts.html").module.poll() if live else Markup("")
    attrs = f'data-job="{esc(job_id)}"' + (f' data-return="{esc(return_to)}"' if return_to else "")
    return _render("job.html", title=f"Job {job_id}", active="jobs", csrf=csrf, job=vm,
                   body_attrs=Markup(attrs), script=script,
                   notice=notice)


_KIND_LABEL = {"sweep": "Sweep", "audit": "Audit", "draft": "Draft",
               "agent": "Coordinator", "dispatch": "Dispatch"}


def render_jobs(jobs_list: Sequence[Mapping[str, Any]], *,
                notice: tuple[str, str] | None = None) -> str:
    rows = [{
        "job_id": j.get("job_id"),
        "label": j.get("label") or j.get("kind") or "",
        "kind": _KIND_LABEL.get(str(j.get("kind") or ""), str(j.get("kind") or "").title()),
        "status": j.get("status", ""),
        "started": j["created_at"].strftime("%b %d %H:%M") if j.get("created_at") else "",
        "started_iso": (j.get("created_at").isoformat() if hasattr(j.get("created_at"), "isoformat") else ""),
    } for j in jobs_list]
    return _render("jobs.html", title="Jobs", active="jobs", rows=rows, notice=notice)


# ── Batch screen, with actions ────────────────────────────────────────────────


def _check_filter_options(check_defs: Sequence[Mapping[str, Any]]) -> str:
    groups: dict[str, list[str]] = {}
    for d in check_defs:
        section = str(d.get("section") or "").title() or "Other"
        code, title = d.get("code"), d.get("title")
        groups.setdefault(section, []).append(
            f'<option value="{esc(code)}">{esc(code)}: {esc(title)}</option>'
        )
    return "".join(
        f'<optgroup label="{esc(section)}">{"".join(options)}</optgroup>'
        for section, options in groups.items()
    )


def _reaudit_confirm(business_name: str) -> Markup:
    """An onsubmit attribute whose string survives any name. json.dumps makes
    the JS literal; esc makes the attribute. The browser undoes the second
    before the first runs."""
    text = f"Re-audit {business_name}? This queues a fresh audit and overwrites the scores on this call list."
    return Markup(esc("return confirm(" + json.dumps(text) + ")"))


def render_batch(batch_id: str, rows: Sequence[Mapping[str, Any]],
                 segments: Mapping[str, int], check_defs: Sequence[Mapping[str, Any]] = (),
                 *, csrf: str, progress: Mapping[str, Any] | None = None,
                 notice: tuple[str, str] | None = None, tab: str = "all",
                 counts: Mapping[str, int] | None = None,
                 sweep_label: str | None = None,
                 excluded: Sequence[Mapping[str, Any]] = (),
                 excluded_known: bool = True, is_lead_list: bool = False) -> str:
    """The call list: one sweep's prospects in call order, under tabs."""
    from app.console import calllist

    tab = calllist.normalize_tab(tab)
    counts = dict(counts) if counts is not None else calllist.tab_counts(segments)
    if tab == "excluded" and "excluded" not in counts:
        counts["excluded"] = len(excluded)
    shown = calllist.filter_rows(rows, tab=tab) if tab != "excluded" else []

    vm = []
    for r in shown:
        scores = r.get("scores") or {}
        needle = f'{r.get("business_name") or ""} {r.get("city") or ""}'.lower()
        # These attributes are what the filter script and the sort read, and a
        # test pins their exact escaping. Built here with esc() and marked, so
        # they come out byte for byte as they always did.
        attrs = (
            f'data-business="{esc(needle)}" data-segment="{esc(r.get("segment") or "incomplete")}" '
            f'data-checks="{esc(json.dumps(r.get("checks") or {}, separators=(",", ":")))}" '
            f'data-sort_rank="{esc(r.get("rank"))}" '
            f'data-sort_business="{esc((r.get("business_name") or "").lower())}" '
            f'data-sort_found="{scores.get("found", -1)}" '
            f'data-sort_chosen="{scores.get("chosen", -1)}" '
            f'data-sort_booked="{scores.get("booked", -1)}" '
            f'data-sort_total="{scores.get("total", -1)}"'
        )
        vm.append({
            "attrs": Markup(attrs),
            "rank": r.get("rank"), "audit_id": r.get("audit_id") or "",
            "business_name": r.get("business_name") or "", "city": r.get("city") or "",
            "chip": Markup(chip(r.get("segment"))),
            "found": scores.get("found", ""), "chosen": scores.get("chosen", ""),
            "booked": scores.get("booked", ""), "total": scores.get("total", ""),
            "phone": r.get("phone") or "",
            "contact": Markup(contact_cell(r.get("contacts") or [])),
            "outreach": Markup(outreach_cell(
                r.get("sequence"), prospect_id=r.get("prospect_id") or "",
                audit_id=r.get("audit_id"), csrf=csrf, can_start=bool(r.get("report_slug")))),
            "findings": calllist.findings_state(r),
            "tags": calllist.row_tags(r),
            "report_slug": r.get("report_slug") or "",
            "can_publish": (not r.get("report_slug")) and r.get("findings_status") == "approved",
            "reaudit_confirm": _reaudit_confirm(str(r.get("business_name") or "this prospect")),
        })

    live = None
    if progress and progress.get("total"):
        done, total = int(progress.get("done", 0) or 0), int(progress["total"])
        live = {"text": "All audits finished." if done >= total else f"{done} of {total} audits finished.",
                "bar": Markup(progress_bar(done, total))}

    excluded_vm = calllist.excluded_rows_vm(excluded) if tab == "excluded" else []
    for e in excluded_vm:
        e["attrs"] = Markup(f'data-business="{esc(e["needle"])}"')

    return _render("calllist.html", title=f"Call list: {sweep_label or batch_id}", active="batches", csrf=csrf,
                   batch_id=batch_id, rows=vm, tab=tab,
                   tabs=calllist.visible_tabs(counts), progress=live,
                   check_options=Markup(_check_filter_options(check_defs)),
                   sweep_label=sweep_label or batch_id, notice=notice,
                   excluded=excluded_vm, excluded_known=excluded_known,
                   undrafted=sum(1 for r in rows if not r.get("findings_status") and not r.get("report_slug")),
                   export_href=f"/console/batches/{esc(batch_id)}/export.csv?tab={tab}",
                   # A city run's leads are worked on the master list; this
                   # page is its audit tools. Say where the calling happens.
                   leads_href=f"/console/leads?run={esc(batch_id)}" if is_lead_list else "")


def _sweep_state(b: Mapping[str, Any]) -> tuple[str, str]:
    """A sweep's pill, from the ledger counts. Finished when every audit is
    done; Failed when the rest failed; Running while anything is still owed."""
    total = int(b.get("total") or 0)
    done = int(b.get("done") or 0)
    failed = int(b.get("failed") or 0)
    if not total:
        return "dim", "Queued"
    if done >= total:
        return "ok", "Finished"
    if failed and done + failed >= total:
        return "bad", "Failed"
    return "tint", "Running"


SWEEP_WINDOWS = ((14, "2 weeks"), (90, "3 months"), (365, "a year"), (3650, "everything"))


def render_batches(batches: Sequence[Mapping[str, Any]], *, days: int = 14,
                   notice: tuple[str, str] | None = None) -> str:
    rows = [{
        "batch_id": b.get("batch_id"),
        "label": Markup(scan_label(b)),
        "state": _sweep_state(b),
        "total": b.get("total", 0), "done": b.get("done", 0),
        "running": b.get("running", 0), "pending": b.get("pending", 0),
        "failed": b.get("failed", 0),
        "bar": Markup(progress_bar(b.get("done", 0), b.get("total", 0))),
        "latest": b.get("latest") or "",
        "latest_iso": (b.get("latest_at").isoformat() if hasattr(b.get("latest_at"), "isoformat") else ""),
        "pct": round(100 * int(b.get("done") or 0) / int(b.get("total") or 1)),
        "title": scan_title(b),
    } for b in batches]
    return _render("sweeps.html", title="Sweeps", active="batches", rows=rows,
                   windows=SWEEP_WINDOWS, days=days, notice=notice)


# ── Audit detail, where approval happens ──────────────────────────────────────

_STATUS_CLASS = {"pass": "pass", "fail": "fail", "skipped": "skip", "error": "fail"}


def findings_predate_audit(findings: Mapping[str, Any] | None,
                           audit: Mapping[str, Any]) -> bool:
    """Whether this site was checked again after its findings were written.

    An audit document is keyed by prospect and batch, so re-checking a site
    overwrites its results in place while the findings keep the text drafted
    against the older ones. A contractor who fixed the very thing we named
    would still read it named, which is the one mistake this report cannot
    afford. Comparing the two timestamps is enough to say so out loud.
    """
    drafted_at = (findings or {}).get("drafted_at")
    started_at = audit.get("started_at")
    if drafted_at is None or started_at is None:
        return False
    try:
        return started_at > drafted_at
    except TypeError:
        # Mixed tz-aware and naive timestamps: not worth a false warning.
        return False


def newer_evidence(findings: Mapping[str, Any] | None, audit: Mapping[str, Any]) -> list[str]:
    """Console-run reports that finished after the findings were drafted, so
    the draft could not have used them: 'Local reach', 'Technical'."""
    drafted_at = (findings or {}).get("drafted_at")
    if drafted_at is None:
        return []
    runs = (("Local reach", (audit.get("local_reach") or {}).get("finished_at")),
            ("Technical", (audit.get("technical") or {}).get("finished_at")),
            ("Technical", (audit.get("lighthouse") or {}).get("measured_at")))
    out: list[str] = []
    for label, when in runs:
        try:
            if when is not None and when > drafted_at and label not in out:
                out.append(label)
        except TypeError:
            continue
    return out


def _confirm_attr(text: str) -> Markup:
    """An onsubmit attribute whose string survives any name. json.dumps makes
    the JS literal; esc makes the attribute. The browser undoes the second
    before the first runs."""
    return Markup(esc("return confirm(" + json.dumps(text) + ")"))


# What the carrier did with a text, as a pill and, when it went wrong, the
# next thing to do. Quo answers "queued" or "sent" at send time; the webhook
# replaces that with delivered, failed or undelivered.
_DELIVERY: dict[str, tuple[tuple[str, str], str | None]] = {
    "delivered": (("ok", "Delivered"), None),
    "failed": (("bad", "Not delivered"),
               "The carrier refused it. Check the number is a mobile, or call instead."),
    "undelivered": (("bad", "Not delivered"),
                    "The carrier could not deliver it. Check the number is a mobile, or call instead."),
    "queued": (("dim", "Sending"), None),
    "sent": (("dim", "Sent, awaiting delivery"), None),
}
_NO_DELIVERY_REPORT = (("dim", "No delivery report"), None)
_CHANNEL_ICON = {"email": "mail", "sms": "message", "call": "phone"}


def outreach_state(sequence: Mapping[str, Any] | None, *, can_start: bool) -> tuple[str, str]:
    """One pill for where a prospect sits in the four-email sequence."""
    from app import outreach

    if not sequence:
        return ("tint", "Due: first email") if can_start else ("dim", "Not started")
    seq = outreach.Sequence.from_dict(sequence)
    if seq.status == outreach.CLOSED:
        reason = outreach.INTENT_LABELS.get(seq.last_intent or "") or seq.closed_reason or "finished"
        return "dim", f"Closed: {reason}"
    if seq.status == outreach.WAITING:
        return "warn", f"Waiting: {outreach.park_reason(seq)}"
    if seq.touch_count == 0:
        return ("tint", "Due: first email") if can_start else ("dim", "Not started")
    label = f"{seq.touch_count} of {seq.max_touches} sent"
    if seq.due():
        return "warn", f"Due today, {label}"
    if seq.next_due_at:
        label += f", next {seq.next_due_at.strftime('%b %d')}"
    return "tint", label


def outreach_context(*, audit: Mapping[str, Any], prospect: Mapping[str, Any],
                     findings: Mapping[str, Any] | None,
                     sequence: Mapping[str, Any] | None,
                     touches: Sequence[Mapping[str, Any]],
                     replies: Sequence[Mapping[str, Any]],
                     report_url: str | None, signature: str, sender_name: str = "",
                     templates: Mapping[str, Any] | None = None,
                     mailbox: str = "", quo_from: str = "") -> dict[str, Any]:
    """Everything the Outreach card shows, computed once and testable.

    Step 1 is the next email, rendered from the template, in editable fields
    with a Send button: the send route behind it sends that one message from
    the operator's mailbox when they press it (rule 4 as amended). Step 2 is
    Mark as sent, for an email sent from somewhere else. The card says in a
    fixed sentence that nothing goes out on its own.
    """
    from app import outreach
    from app.console import compose as composer
    from app.report.publish import followup_findings

    published = bool(audit.get("report_slug"))
    seq = outreach.Sequence.from_dict(sequence) if sequence else None
    pool = list((findings or {}).get("findings") or [])
    later = followup_findings(findings) if findings else []
    max_touches = seq.max_touches if seq else (outreach.touches_supported(len(pool)) or 1)
    sent = seq.touch_count if seq else 0
    is_open = seq.is_open if seq else True
    next_ordinal = sent + 1
    owner_email = prospect.get("owner_email") or None
    recipient = owner_email or "the owner (no address on record)"

    step1: dict[str, Any] = {"mode": "hidden"}
    if is_open and next_ordinal <= max_touches:
        if not published:
            step1 = {"mode": "unpublished"}
        else:
            draft = composer.compose(ordinal=next_ordinal, prospect=prospect,
                                     report_url=report_url or "", findings_doc=findings,
                                     signature=signature, sender_name=sender_name,
                                     templates=templates)
            if next_ordinal == 1:
                note = "Carries the report link and the three findings."
            else:
                fu = later[next_ordinal - 2] if len(later) >= next_ordinal - 1 else {}
                seen = " ".join(str(fu.get("what_we_saw") or "").split())
                note = (f"Carries follow-up finding {next_ordinal - 1}: "
                        f"{seen[:80]}{'...' if len(seen) > 80 else ''}")
            step1 = {"mode": "compose" if owner_email else "no_address",
                     "href": composer.fit_mailto(draft), "note": note,
                     "to": owner_email or "", "subject": draft.subject, "body": draft.body,
                     "warnings": list(draft.warnings), "ordinal": next_ordinal,
                     "max": max_touches,
                     # {to} is filled in by the page from the To field when
                     # Send is pressed, so editing the address changes the
                     # sentence in the confirm.
                     "confirm": (f"Send email {next_ordinal} of {max_touches} to {{to}}"
                                 f"{' from ' + mailbox if mailbox else ''}? It leaves your mailbox now."),
                     "menu": variable_menu(tpl_values(next_ordinal, prospect, report_url or "",
                                                      findings, sender_name, signature))}

    step2 = {"show": published and is_open and next_ordinal <= max_touches,
             "confirm": _confirm_attr(
                 f"Mark email {next_ordinal} of {max_touches} to {recipient} as sent? "
                 "This only records that you already sent it from your own mailbox. "
                 "Nothing is sent from here.")}

    events: list[tuple[Any, dict[str, Any]]] = []
    email_sent_on: dict[int, str] = {}
    for t in touches:
        when = t.get("sent_at")
        stamp = when.strftime("%b %d") if hasattr(when, "strftime") else ""
        channel = t.get("channel") or "email"
        badge = note = None
        if channel == "sms":
            text = f"Text sent {stamp}".strip()
            if t.get("to"):
                text += f" to {t['to']}"
            badge, note = _DELIVERY.get(str(t.get("delivery_status") or ""), _NO_DELIVERY_REPORT)
        elif channel == "call":
            mins = int(t.get("duration") or 0) // 60
            text = f"Call {stamp}".strip() + (f", {mins} min" if mins else "") if t.get("answered", True) else f"Call {stamp}, no answer".strip()
            if t.get("summary"):
                text += ". " + " ".join(str(x) for x in t["summary"])[:160]
        else:
            text = f"Email {t.get('ordinal', '?')} sent {stamp}".strip()
            if t.get("to"):
                text += f" to {t['to']}"
            if t.get("sent_via") == "console":
                text += " from the console"
            if t.get("ordinal"):
                email_sent_on[int(t["ordinal"])] = stamp
        events.append((when, {"kind": "sent", "channel": channel, "icon": _CHANNEL_ICON.get(channel, "mail"),
                              "text": text, "badge": badge, "note": note}))
    for r in replies:
        when = r.get("received_at")
        stamp = when.strftime("%b %d") if hasattr(when, "strftime") else ""
        label = outreach.INTENT_LABELS.get(str(r.get("intent") or ""), str(r.get("intent") or "reply"))
        excerpt = " ".join(str(r.get("excerpt") or "").split())[:120]
        who = f" ({r.get('from_email')})" if r.get("from_email") else ""
        text = f"Reply {stamp}: {label}{who}".strip()
        if excerpt:
            text += f'. "{excerpt}"'
        events.append((when, {"kind": "reply", "channel": r.get("channel") or "email", "icon": "reply",
                              "text": text, "badge": None, "note": None}))
    events.sort(key=lambda e: (e[0] is None, e[0] or 0))
    timeline = [e for _, e in events]

    nxt = None
    if seq and seq.status == outreach.CLOSED:
        _, text = outreach_state(sequence, can_start=published)
        nxt = text + "."
    elif seq and seq.status == outreach.WAITING:
        nxt = (f"Waiting: {outreach.park_reason(seq)}. Log the reply outcome from the CLI "
               "(python -m app.cli replies) to continue.")
    elif sent and seq and seq.next_due_at:
        due = seq.next_due_at.strftime("%b %d")
        fu = later[next_ordinal - 2] if next_ordinal >= 2 and len(later) >= next_ordinal - 1 else None
        if fu:
            seen = " ".join(str(fu.get("what_we_saw") or "").split())
            nxt = f"Next due {due}, carrying follow-up finding {next_ordinal - 1}: {seen[:120]}"
        else:
            nxt = f"Next due {due}. No findings left for another email; the sequence closes after this one."

    text: dict[str, Any] = {"show": False}
    if is_open or not seq:
        draft = composer.compose_text(prospect=prospect, report_url=report_url or "",
                                      findings_doc=findings, signature=signature,
                                      sender_name=sender_name, templates=templates)
        text = {"show": True, "to": draft.to or "", "body": draft.body,
                "warnings": list(draft.warnings), "published": published,
                "in_quo": bool(prospect.get("quo_contact_id")),
                "confirm": (f"Send this text to {{to}}{' from ' + quo_from if quo_from else ''}? "
                            "It leaves your Quo number now."),
                "menu": variable_menu(tpl_values(1, prospect, report_url or "", findings,
                                                 sender_name, signature))}

    # One chip per email in the sequence: sent (with its date), the one due
    # next, or later. The modal header shows where the sequence stands
    # without reading the timeline.
    due_label = seq.next_due_at.strftime("%b %d") if seq and seq.next_due_at else ""
    emails = []
    for n in range(1, max_touches + 1):
        if n <= sent:
            emails.append({"n": n, "state": "sent", "when": email_sent_on.get(n, "")})
        elif n == next_ordinal and is_open:
            emails.append({"n": n, "state": "next", "when": "due " + due_label if due_label and sent else ""})
        else:
            emails.append({"n": n, "state": "later", "when": ""})

    return {"state": outreach_state(sequence, can_start=published),
            "step1": step1, "step2": step2, "timeline": timeline, "next": nxt,
            "mailbox": mailbox or "your connected mailbox",
            "quo_from": quo_from, "text": text,
            "emails": emails, "sent": sent, "max": max_touches, "next_ordinal": next_ordinal,
            "is_open": is_open, "published": published,
            "can_publish": (not published) and (findings or {}).get("status") == "approved",
            "hunter_checked": bool(prospect.get("hunter_checked_at")),
            "hunter_found": len([c for c in prospect.get("hunter_contacts") or []
                                 if c.get("status") in ("valid", "risky")]),
            "status": seq.status if seq else None, "due": bool(seq and seq.due()),
            "due_label": due_label, "owner_email": owner_email or "",
            "waiting": outreach.park_reason(seq) if seq and seq.status == outreach.WAITING else "",
            "texts": [e for e in timeline if e["channel"] == "sms" and e["kind"] == "sent"][::-1][:3],
            "tab": "email" if step1["mode"] != "hidden" else "activity"}


def tpl_values(ordinal: int, prospect: Mapping[str, Any], report_url: str,
               findings: Mapping[str, Any] | None, sender_name: str, signature: str) -> dict[str, str]:
    from app import outreach_templates as tpl
    return tpl.values_for(ordinal=ordinal, prospect=prospect, report_url=report_url,
                          findings_doc=findings, sender_name=sender_name, signature=signature)


def _variables() -> dict[str, str]:
    from app import outreach_templates as tpl
    return tpl.VARIABLES


VARIABLE_GROUPS: list[tuple[str, list[tuple[str, str]]]] = [
    ("Their info", [("first_name", "user"), ("business", "building"), ("city", "pin"),
                    ("domain", "globe"), ("phone", "phone")]),
    ("The report", [("report_url", "link"), ("findings", "list"), ("finding_1", "hash"),
                    ("finding_2", "hash"), ("finding_3", "hash"), ("followup", "file"),
                    ("followup_means", "file")]),
    ("Your info", [("sender_name", "pen"), ("signature", "mail")]),
]


def variable_menu(values: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """The Variables menu: three groups, each row a name, an icon and what it
    becomes. With a prospect's values, a row that would render empty is
    marked so the operator sees it before inserting it."""
    described = _variables()
    out = []
    for title, rows in VARIABLE_GROUPS:
        out.append({"title": title, "rows": [
            {"name": name, "icon": ic, "what": described.get(name, ""),
             "empty": values is not None and not str(values.get(name) or "").strip()}
            for name, ic in rows if name in described]})
    return out


_LH_CATEGORIES = (("performance", "Performance"), ("accessibility", "Accessibility"),
                  ("best_practices", "Best practices"), ("seo", "SEO"))
_LH_ISSUE_GROUP = {"performance": "Performance", "accessibility": "Accessibility",
                   "best-practices": "Best practices", "seo": "SEO"}


def _secs(ms: Any) -> str:
    return f"{ms / 1000:.1f} s" if isinstance(ms, (int, float)) else "n/a"


def technical_view(audit: Mapping[str, Any], prospect: Mapping[str, Any],
                   evidence: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The console's Technical section: Lighthouse as Google measured it on a
    phone, and the DataForSEO crawl when one has been run. Console only."""
    from app.tools.pagespeed import psi_page_url

    lh = audit.get("lighthouse") or {}
    scores = lh.get("scores") or {}

    def band(v: Any) -> str:
        if not isinstance(v, (int, float)):
            return "none"
        return "good" if v >= 90 else "ok" if v >= 50 else "poor"

    metrics = lh.get("metrics") or {}
    cls = metrics.get("cls")
    issues: dict[str, list[dict[str, str]]] = {}
    for item in lh.get("issues") or []:
        issues.setdefault(_LH_ISSUE_GROUP.get(item.get("category"), "Other"), []).append(item)
    measured = lh.get("measured_at")
    site = prospect.get("website_url") or ""

    from app.tools import onpage

    crawl = {"status": "", "health": None, "pages_crawled": 0, "cms": "", "site": [], "issues": [],
             "error": "", "max_pages": 0, "browser": False, "task_id": "", **(audit.get("technical") or {})}
    # Labels come from today's table, so a stored crawl picks up a corrected one.
    crawl["issues"] = [{**i, "label": onpage.LABELS.get(i.get("key"), i.get("label"))} for i in crawl["issues"]]
    if crawl["status"] == "done" and crawl["health"] is None and not crawl["pages_crawled"]:
        # Crawls from before robot checks were caught finished as "done" with
        # nothing in them. Say what happened instead of "no crawl yet".
        crawl.update(status="blocked", error="The site shows crawlers a robot check, so no pages came "
                                             "back. Run technical audit again: it will crawl in a real browser.")
    for key in ("started_at", "finished_at"):
        when = crawl.get(key)
        crawl[key] = when.strftime("%b %d") if hasattr(when, "strftime") else ""
    return {
        "has_lighthouse": bool(lh),
        "gauges": [{"label": label, "value": scores.get(key), "band": band(scores.get(key))}
                   for key, label in _LH_CATEGORIES],
        "metrics": [
            ("Largest paint", _secs(metrics.get("lcp_ms")),
             "real visitors" if metrics.get("lcp_source") == "field" else "simulated phone"),
            ("First paint", _secs(metrics.get("fcp_ms")), ""),
            ("Speed index", _secs(metrics.get("speed_index_ms")), ""),
            ("Blocking time", f"{round(metrics['tbt_ms'])} ms" if isinstance(metrics.get("tbt_ms"), (int, float)) else "n/a", ""),
            ("Layout shift", f"{cls:.3f}" if isinstance(cls, (int, float)) else "n/a", ""),
        ],
        "issues": list(issues.items()),
        "psi_url": lh.get("psi_url") or (psi_page_url(site) if site else ""),
        "measured": measured.strftime("%b %d, %Y") if hasattr(measured, "strftime") else "",
        "shot": next((e.get("url") for e in evidence if e.get("kind") == "lighthouse" and e.get("url")), None),
        "crawl": crawl,
        "can_run": bool(site),
    }


def short_url(url: str) -> str:
    """A link's path for display, the host dropped: the dialog is about one site."""
    from urllib.parse import unquote, urlsplit

    parts = urlsplit(url)
    path = unquote(parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    return path if len(path) <= 90 else path[:87] + "..."


_env.filters["short_url"] = short_url


def render_issue(found: Mapping[str, Any] | None, *, error: str = "", note: str = "") -> str:
    return _env.get_template("_issue.html").render(d=found or {"rows": []}, error=error, note=note)


def report_parts_view(audit: Mapping[str, Any], evidence: Sequence[Mapping[str, Any]], *,
                      report_url: str | None) -> dict[str, Any]:
    """The 'On the report' panel: the screenshot and the optional sections."""
    from app.report import extras

    saved = audit.get("report_extras") or {}
    when = saved.get("updated_at")
    stamp = when.strftime("%b %d") if hasattr(when, "strftime") else "earlier"
    return {
        "screenshot": next((e.get("url") for e in evidence if e.get("kind") == "screenshot" and e.get("url")), None),
        "speed_on": stamp if saved.get("speed") else "",
        "site_check_on": stamp if saved.get("site_check") else "",
        # On by default until someone saves a choice: ticked when it will be
        # added, and labelled so it never looks like a choice someone made.
        "site_check_default": bool(saved.get("default")) or (
            not saved.get("chosen") and not saved.get("site_check") and not audit.get("report_slug")),
        "speed_ready": extras.speed_snapshot(audit.get("lighthouse") or {}) is not None,
        "site_check_ready": extras.site_check_snapshot(audit.get("technical") or {}, with_items=False) is not None,
        "positions_on": stamp if saved.get("positions") else "",
        "reach_on": stamp if saved.get("reach") else "",
        "rivals_on": bool((saved.get("reach") or {}).get("rivals"))
                     or any(o.get("name") for o in (saved.get("reviews") or {}).get("others") or [])
                     or any(a.get("names") for a in (saved.get("ai") or {}).get("answers") or []),
        "reviews_on": stamp if saved.get("reviews") else "",
        "demand_on": stamp if saved.get("demand") else "",
        "ai_on": stamp if saved.get("ai") else "",
        "reach_ready": (audit.get("local_reach") or {}).get("status") == "done",
        "published": bool(audit.get("report_slug")),
        "report_url": report_url if audit.get("report_slug") else None,
    }


def _and_list(items: Sequence[str]) -> str:
    """'A', 'A and B', 'A, B and C'."""
    return " and ".join(items) if len(items) < 3 else f"{', '.join(items[:-1])} and {items[-1]}"


def cautions_view(audit: Mapping[str, Any]) -> dict[str, Any]:
    """Tools on the site that can make our results read wrong, and how."""
    from app.tools import stack

    tools = stack.found_on(audit)
    return {
        "tools": [{"label": t.label, "effect": t.effect} for t in tools],
        "names": _and_list([t.label if t.key != "robot_check" else "a robot check" for t in tools]),
        # Checks read from the page itself: a challenge page or a held-back
        # widget can turn a pass into a fail.
        "affects_checks": stack.any_of(tools, "challenge") or stack.any_of(tools, "delays_scripts"),
    }


def reach_view(audit: Mapping[str, Any], prospect: Mapping[str, Any],
               evidence: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """The console's Local reach section: Maps positions around the business,
    laid over a Google map of the area when the run saved one, and who holds
    the top three instead. Console only."""
    from urllib.parse import quote

    from app.tools import reach, staticmap

    r = {"status": "", "error": "", "keyword": reach.KEYWORDS[0], "size": reach.GRID_SIZES[0],
         "radius_miles": reach.RADII_MILES[1], "points": [], "answered": 0, "top3": 0, "found": 0,
         "average_rank": None, "competitors": [], "cost": 0.0, **(audit.get("local_reach") or {})}
    size = int(r["size"] or 0)
    middle = (size - 1) // 2
    center = r.get("center") or {}
    zoom = (r.get("map") or {}).get("zoom")
    map_url = None
    if zoom and not (r.get("map") or {}).get("error") and center.get("lat") is not None:
        map_url = next((e.get("url") for e in evidence if e.get("kind") == "reach_map" and e.get("url")), None)
    rows: list[list[dict[str, Any]]] = [[] for _ in range(size)]
    for pt in sorted(r["points"], key=lambda p: (p.get("row", 0), p.get("col", 0))):
        rank = pt.get("rank")
        if pt.get("empty"):
            label, band, note = "", "empty", "Google Maps lists no roofers at this spot."
        elif pt.get("error"):
            label, band, note = "?", "none", "This search did not come back."
        elif rank is None:
            label, band, note = "20+", "miss", "Not in the first 20."
        else:
            label = str(rank)
            band = "good" if rank <= 3 else "ok" if rank <= 10 else "poor"
            note = f"Listed {rank}."
        top = ", ".join(pt.get("top") or [])
        row = pt.get("row", 0)
        x = y = None
        if map_url:
            x, y = staticmap.offset((center["lat"], center["lng"]), pt.get("lat"), pt.get("lng"), zoom)
        if 0 <= row < size:
            rows[row].append({
                "label": label, "band": band, "x": x, "y": y, "note": note,
                "id": f"spot-{row}-{pt.get('col', 0)}", "top": list(pt.get("top") or []),
                "center": row == middle and pt.get("col") == middle,
                "title": note + (f" Top three: {top}." if top else ""),
                "href": (f"https://www.google.com/maps/search/{quote(str(r['keyword']))}/"
                         f"@{pt.get('lat')},{pt.get('lng')},13z"),
            })
    answered = r["answered"] or 0
    finished = r.get("finished_at")
    return {
        **r,
        "rows": rows,
        "map_url": map_url,
        # A finished run with no map under it (run before maps existed, or the
        # map failed) can get one without searching again.
        "can_add_map": bool(r["points"]) and not map_url and r.get("status") == "done"
                       and center.get("lat") is not None,
        "map_error": (r.get("map") or {}).get("error") or "",
        "has_grid": bool(r["points"]),
        "top3_pct": round(100 * r["top3"] / answered) if answered else 0,
        "found_pct": round(100 * r["found"] / answered) if answered else 0,
        "finished": finished.strftime("%b %d, %Y") if hasattr(finished, "strftime") else "",
        "can_run": isinstance(prospect.get("lat"), (int, float)) and isinstance(prospect.get("lng"), (int, float)),
        "keywords": reach.KEYWORDS, "sizes": reach.GRID_SIZES, "radii": reach.RADII_MILES,
        "center_note": (f"Ringed: the middle of {r.get('center_label')}" if r.get("center_on") == "town"
                        else "Ringed: the business"),
        "centers": [("business", "Their business pin"),
                    ("town", f"The middle of {prospect.get('city')}" if prospect.get("city") else "Their town")],
        "center_choice": r.get("center_on") or reach.default_center(prospect),
        "empty_count": int(r.get("empty") or 0),
    }


REPORT_FLOW_STEPS = ("Draft findings", "Choose three", "Publish report", "First email", "Follow-ups")


def report_flow(*, audit_id: str, findings_status: str | None, report_slug: str,
                o: Mapping[str, Any], csrf: str, deal: Mapping[str, Any] | None = None,
                prospect: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Where this prospect is in draft, choose, publish, email, follow up,
    and the one thing to do next. The page puts this at the top so the next
    step is never somewhere the operator has to remember."""
    from app import outreach

    aid = esc(audit_id)
    open_report = (Markup(f'<a class="btn btn-ghost" href="/{esc(report_slug)}" target="_blank" '
                          f'rel="noopener noreferrer">{icon("external")} Open report</a>')
                   if report_slug else None)

    def post(action: str, label: str) -> Markup:
        return Markup(f'<form class="inline" method="post" action="/console/audits/{aid}/{action}">'
                      f'{csrf_field(csrf)}<button type="submit" class="btn btn-primary">{label}</button></form>')

    def opener(label: str, primary: bool = True) -> Markup:
        cls = "btn btn-primary" if primary else "btn"
        return Markup(f'<button type="button" class="{cls}" data-open="outreach" aria-haspopup="dialog" '
                      f'aria-controls="outreach">{icon("mail")} {esc(label)}</button>')

    sent, total = int(o.get("sent") or 0), int(o.get("max") or 1)
    closed = o.get("status") == outreach.CLOSED
    if not findings_status:
        stage = 0
        nxt = {"title": "Draft the findings",
               "body": "The model ranks the problems costing this prospect the most work and "
                       "explains each in plain language. You pick the three the owner reads.",
               "cta": post("draft", "Draft findings")}
    elif findings_status == "draft":
        stage = 1
        nxt = {"title": "Choose the three findings for the report",
               "body": "Tick three below, in the order the owner should read them. The rest "
                       "become follow-up emails, one per email. Choosing sends nothing.",
               "cta": Markup('<a class="btn btn-primary" href="#findings">Choose findings</a>')}
    elif not report_slug:
        stage = 2
        nxt = {"title": "Publish the report",
               "body": "Puts the three findings on a private link only this prospect gets. "
                       "Publishing sends nothing; the first email carries the link.",
               "cta": post("publish", "Publish report"),
               "secondary": Markup('<a class="btn btn-ghost" href="#findings">Review findings</a>')}
    elif closed:
        stage = len(REPORT_FLOW_STEPS)
        nxt = {"title": o["state"][1],
               "body": "Nothing more is scheduled for this prospect.",
               "cta": opener("Open outreach", primary=False), "secondary": open_report}
    elif o.get("waiting"):
        stage = 3 if sent == 0 else 4
        nxt = {"title": f"Waiting: {o['waiting']}",
               "body": "The sequence is paused on their reply. Log the outcome from the CLI "
                       "(python -m app.cli replies) to continue.",
               "cta": opener("Open outreach", primary=False), "secondary": open_report}
    elif sent == 0:
        stage = 3
        to = o.get("owner_email") or "the owner (find an address first)"
        nxt = {"title": "Send the first email",
               "body": f"Goes from {o.get('mailbox')} to {to} with the report link and the three "
                       "findings. You read and edit it before it sends.",
               "cta": opener("Write email 1"), "secondary": open_report}
    else:
        stage = 4
        n = int(o.get("next_ordinal") or sent + 1)
        if o.get("due"):
            title = f"Email {n} of {total} is due today"
        elif o.get("due_label"):
            title = f"Email {n} of {total} is due {o['due_label']}"
        else:
            title = f"Email {n} of {total} is next"
        nxt = {"title": title,
               "body": "Each follow-up carries one held-back finding, so every email says "
                       "something new.",
               "cta": opener(f"Write email {n}", primary=bool(o.get("due"))), "secondary": open_report}

    # A status set by hand outranks the ledger: once a call is booked, the
    # next thing is a conversation, not another email.
    from app.console import leads as _leads
    status = _leads.status_of(deal or {}, prospect or {})
    if status in _leads.STOPS_EMAIL:
        label = _leads.STATUS_LABELS[status]
        nxt = {"title": f"Status: {label}",
               "body": {"call_booked": "Follow-up emails stopped when the call was booked. "
                                       "Everything from here happens by hand.",
                        "proposal_sent": "Waiting on their answer to the proposal. Follow-up "
                                         "emails are stopped.",
                        "won": "Won. Follow-up emails are stopped.",
                        "not_interested": "Not interested. Follow-up emails are stopped.",
                        "do_not_contact": "Do not contact. Suppressed for good; nothing more "
                                          "goes to them."}[status],
               "cta": opener("Open outreach", primary=False), "secondary": open_report}
    nxt.setdefault("secondary", None)
    first_sent = (o.get("emails") or [{}])[0].get("when", "") if sent else ""
    subs = {3: f"sent {first_sent}" if first_sent else "",
            4: f"{max(0, sent - 1)} of {max(0, total - 1)} sent" if sent and total > 1 else ""}
    steps = [{"label": label, "state": "done" if i < stage else "current" if i == stage else "todo",
              "sub": subs.get(i, "")}
             for i, label in enumerate(REPORT_FLOW_STEPS)]
    return {"steps": steps, "stage": stage, "next": nxt,
            "status": status}


def render_audit(*, audit: Mapping[str, Any], prospect: Mapping[str, Any],
                 checks: Sequence[Mapping[str, Any]], definitions: Mapping[str, Any],
                 findings: Mapping[str, Any] | None, evidence: Sequence[Mapping[str, Any]],
                 csrf: str, notice: tuple[str, str] | None = None,
                 sequence: Mapping[str, Any] | None = None,
                 touches: Sequence[Mapping[str, Any]] = (),
                 replies: Sequence[Mapping[str, Any]] = (),
                 history: Sequence[Mapping[str, Any]] | None = (),
                 report_url: str | None = None,
                 signature: str = "Relay for Roofers", sender_name: str = "",
                 templates: Mapping[str, Any] | None = None, mailbox: str = "",
                 quo_from: str = "", sweep_label: str | None = None,
                 deal: Mapping[str, Any] | None = None,
                 operators: Sequence[str] = ()) -> str:
    """One prospect: scores, findings, outreach, every check, the evidence."""
    from urllib.parse import urlparse

    from app.console import calllist

    scores = audit.get("scores") or {}
    audit_id = str(audit.get("audit_id") or audit.get("id") or "")
    prospect_id = str(audit.get("prospect_id") or prospect.get("place_id") or "")
    name = str(prospect.get("business_name") or "Prospect")

    # ── header ────────────────────────────────────────────────────────────
    website = prospect.get("website_url") or "#"
    lede = (f'{esc(prospect.get("city") or "")} &middot; '
            f'<a href="{esc(website)}" target="_blank" rel="noopener noreferrer">'
            f'{esc(prospect.get("domain") or "no website")}</a>')
    if prospect.get("maps_uri"):
        lede += (f' &middot; <a href="{esc(prospect["maps_uri"])}" target="_blank" '
                 'rel="noopener noreferrer">Google Business Profile</a>')
    state = (findings or {}).get("status")

    landing = None
    if audit.get("landing_url"):
        path = urlparse(audit["landing_url"]).path or "/"
        if path not in ("", "/"):
            landing = {"url": audit["landing_url"], "path": path}
    partial = list(audit.get("partial_sections") or [])
    finished = audit.get("finished_at")

    p_vm = {
        "audit_id": audit_id, "prospect_id": prospect_id, "name": name,
        "batch_id": audit.get("batch_id") or "", "sweep_label": sweep_label or "Sweep",
        "lede": Markup(lede),
        "scores": {k: scores.get(k, 0) for k in ("found", "chosen", "booked", "total")},
        "chip": Markup(chip(audit.get("segment"))), "band": audit.get("band") or "",
        "landing": landing, "crawl_error": audit.get("crawl_error") or "",
        "partial_sections": ", ".join(partial), "partial_count": len(partial),
        "audited": finished.strftime("%b %d, %Y") if hasattr(finished, "strftime") else "",
        "report_slug": audit.get("report_slug") or "",
        "findings_state": calllist.findings_state({"report_slug": audit.get("report_slug"),
                                                   "findings_status": state}),
        "reaudit_confirm": _confirm_attr(f"Re-audit {name}? This queues a fresh audit."),
        "suppress_confirm": _confirm_attr(f"Never contact {name} again? This cannot be undone here."),
    }

    # ── findings ──────────────────────────────────────────────────────────
    f_vm = None
    if findings:
        from app.agents import extra_evidence

        pool = list(findings.get("findings") or [])
        selected = [int(o) for o in (findings.get("selected") or [])]
        draft = state == "draft"
        later = [int(x.get("ordinal") or 0) for x in pool
                 if int(x.get("ordinal") or 0) not in selected]
        cards = []
        for position, item in enumerate(pool, start=1):
            ordinal = int(item.get("ordinal") or 0)
            tag = None
            if not draft:
                if ordinal in selected:
                    tag = ("ok", f"report, number {selected.index(ordinal) + 1}")
                elif ordinal in later:
                    tag = ("dim", f"follow up {later.index(ordinal) + 1}")
            cards.append({"ordinal": ordinal, "preticked": position <= 3, "tag": tag,
                          "saw": item.get("what_we_saw") or "",
                          "means": item.get("what_it_means") or "",
                          "fix": item.get("what_fixing_takes") or "",
                          "source": ("Written by you" if item.get("custom") else
                                     (f"From {extra_evidence.SOURCE_LABEL[item['code']]}"
                                      if item.get("code") in extra_evidence.SOURCE_LABEL else "")),
                          "custom": bool(item.get("custom")), "edited": bool(item.get("edited")),
                          "on_report": not draft and ordinal in selected,
                          "flags": ", ".join(item.get("mechanism_flags") or [])})
        held = max(0, len(pool) - 3)
        thin = ""
        if not draft and held < 3:
            thin = (f"{held} held back, so this prospect gets {held + 1} "
                    f"email{'s' if held else ''} rather than four. There was not enough "
                    "wrong with the site to say something new a fourth time.")
        f_vm = {"draft": draft, "cards": cards, "stale": findings_predate_audit(findings, audit),
                "newer": newer_evidence(findings, audit),
                # Once a report is out, its findings feed the follow-ups; a
                # redraft would pull the ground out from under them.
                "can_redraft": not audit.get("report_slug"),
                "published": bool(audit.get("report_slug")),
                "needs_review": bool(findings.get("needs_review")),
                "can_publish": state == "approved" and not audit.get("report_slug"),
                "thin_note": thin}

    # ── checks by section ─────────────────────────────────────────────────
    subs = {
        "found": "Can a homeowner searching for a roofer find them at all?",
        "chosen": "Once found, do they look like a safe choice?",
        "booked": "If someone wants to hire them, can they actually get through? "
                  "Worth the most, because this is where jobs quietly go missing.",
        "measurement": "Background information only. Not scored.",
    }
    grouped: dict[str, list] = {k: [] for k in subs}
    for c in sorted(checks, key=lambda c: definitions.get(c.get("code"), {}).get("sort_order", 0)):
        d = definitions.get(c.get("code")) or {}
        if d.get("section") in grouped:
            status = str(c.get("status") or "")
            grouped[d["section"]].append({
                "code": c.get("code") or "", "title": d.get("title") or "",
                "cls": _STATUS_CLASS.get(status, ""), "result": status.title(),
                "points": f"{c.get('points_awarded', 0)}/{d.get('points', 0)}",
                "points_awarded": c.get("points_awarded", 0),
                "note": c.get("note") or "",
            })
    sections = [{"title": k.title(), "sub": subs[k], "rows": v} for k, v in grouped.items() if v]

    # ── evidence ──────────────────────────────────────────────────────────
    def evidence_item(e: Mapping[str, Any]) -> str:
        url = e.get("url")
        kb = round((e.get("size_bytes") or 0) / 1024)
        when = e.get("captured_at")
        stamp = when.strftime("%b %d") if hasattr(when, "strftime") else ""
        origin = {"retaken": f"retaken {stamp}", "uploaded": f"uploaded {stamp}"}.get(
            str(e.get("source") or ""), "captured during the audit")
        caption = (f'<p class="muted evidence-cap">{esc(e.get("kind"))} '
                   f'&middot; {kb} KB {esc(origin)}</p>')
        if url and e.get("kind") == "screenshot":
            return (f'<a href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
                    f'<img class="evidence-shot" src="{esc(url)}" '
                    f'alt="Landing page as captured during the audit"></a>{caption}')
        if url:
            return (f'<p><a href="{esc(url)}" target="_blank" rel="noopener noreferrer">'
                    f'{esc(e.get("kind"))}</a>{caption}')
        problem = e.get("url_error")
        return (f'<p class="muted">{esc(e.get("kind"))}: {esc(e.get("gcs_path"))} '
                f'({kb} KB)' + (f' &middot; could not sign a link: {esc(problem)}'
                                if problem else "") + "</p>")

    evidence_html = Markup("".join(evidence_item(e) for e in evidence))

    history_note = None
    if history is None:
        history_note = "Score history is not available yet."
        history = ()
    elif len(history) <= 1:
        history_note = "No earlier audits for this prospect."
    h_vm = [{
        "date": h["finished_at"].strftime("%b %d, %Y") if hasattr(h.get("finished_at"), "strftime") else "",
        "date_iso": (h.get("finished_at").isoformat() if hasattr(h.get("finished_at"), "isoformat") else ""),
        "sweep": h.get("sweep_label") or h.get("batch_id") or "",
        "found": (h.get("scores") or {}).get("found", ""), "chosen": (h.get("scores") or {}).get("chosen", ""),
        "booked": (h.get("scores") or {}).get("booked", ""), "total": (h.get("scores") or {}).get("total", ""),
        "chip": Markup(chip(h.get("segment"))), "partial": bool(h.get("partial")),
        "current": h.get("audit_id") == audit_id,
    } for h in history]

    o_vm = outreach_context(audit=audit, prospect=prospect, findings=findings,
                            sequence=sequence, touches=touches, replies=replies,
                            report_url=report_url, signature=signature,
                            sender_name=sender_name, templates=templates, mailbox=mailbox,
                            quo_from=quo_from)
    wf = report_flow(audit_id=audit_id, findings_status=state if findings else None,
                     report_slug=str(audit.get("report_slug") or ""), o=o_vm, csrf=csrf,
                     deal=deal, prospect=prospect)
    # The same row the lists show, so the page and the list never disagree
    # about this lead's status, pain or the number to dial.
    from app.console import leads as _leads_mod
    lead = _leads_mod.one(prospect_id, prospect=prospect, audits=[{**audit, "audit_id": audit_id}],
                          sequence=sequence, touches=list(touches), replies=list(replies), deal=deal)
    from app import outreach as _outreach
    from app.console import callnotes
    notes = callnotes.build(prospect=prospect, audit=audit, checks=checks, definitions=definitions,
                            findings_doc=findings, touches=touches, replies=replies,
                            report_url=report_url, intent_labels=_outreach.INTENT_LABELS)

    tech = technical_view(audit, prospect, evidence or ())
    return _render("prospect.html", title=name, active="leads", csrf=csrf, tech=tech, lead=lead,
                   pain_pill=PAIN_PILL,
                   reach=reach_view(audit, prospect, evidence or ()), cautions=cautions_view(audit),
                   rp=report_parts_view(audit, evidence or (), report_url=report_url),
                   evidence_count=len(list(evidence or ())),
                   p=p_vm, f=f_vm, o=o_vm, wf=wf, notes=notes, sections=sections, evidence_html=evidence_html,
                   history=h_vm if len(h_vm) > 1 else [], history_note=history_note,
                   notice=notice)


# Pill kinds for the two call-list pains. Phone is the one we sell hardest.
PAIN_PILL = {"phone": "tint", "website": "info"}


def render_leads(rows: Sequence[Mapping[str, Any]], *, filters: Any = None, view: str = "table",
                 tab: str = "", operators: Sequence[str] = (), call_list: Mapping[str, Any] | None = None,
                 runs: Sequence[Mapping[str, Any]] = (),
                 csrf: str, notice: tuple[str, str] | None = None) -> str:
    """The master list, or one call list over it: a table, or a board by status.
    Rows are read only; a lead opens in the call panel."""
    import dataclasses
    from urllib.parse import urlencode

    from app import painpoint
    from app.console import leads

    f = filters or leads.Filters()
    view = view if view in ("table", "board") else "table"
    narrowed = leads.apply(rows, f)
    counts = leads.counts(narrowed)
    # Land on what needs doing; when nothing does, on everything.
    if tab not in dict(leads.TABS):
        tab = "action" if counts["action"] else "all"
    shown = leads.filter_rows(narrowed, tab=tab if view == "table" else
                              ("action" if tab == "action" else "all"))
    on_list = call_list is not None

    def query_of(flt: Any) -> dict[str, str]:
        query = flt.to_query()
        # The saved filters live on the list, not the URL.
        return {k: v for k, v in query.items() if k in ("q", "owner")} if on_list else query

    def href(flt: Any = f, **over: str) -> str:
        params = {**query_of(flt), "view": view, "tab": tab, **over}
        return "?" + urlencode({k: v for k, v in params.items() if v})

    # Owner is a quick pick, not a dropdown: two people work these lists.
    owner_links = [("Everyone", href(dataclasses.replace(f, owner="")), not f.owner)]
    owner_links += [(o, href(dataclasses.replace(f, owner=o)), f.owner == o) for o in operators]
    owner_links.append(("Unowned", href(dataclasses.replace(f, owner=leads.UNOWNED)), f.owner == leads.UNOWNED))

    # What is narrowing the list right now, each removable on its own.
    chips: list[tuple[str, str]] = []
    if not on_list:
        opts = {key: dict(pairs) for key, pairs in leads.options(rows, operators, runs).items()}

        def without(field: str, value: str) -> str:
            kept = tuple(v for v in getattr(f, field) if v != value)
            return href(dataclasses.replace(f, **{field: kept}))

        for field, key in (("runs", "run"), ("markets", "market"), ("pains", "pain"),
                           ("statuses", "status"), ("segments", "segment")):
            chips += [(opts[key].get(v, v), without(field, v)) for v in getattr(f, field)]
        if f.include_excluded:
            chips.append(("Gate excluded shown", href(dataclasses.replace(f, include_excluded=False))))
        if f.include_earlier:
            chips.append(("Earlier sweeps included", href(dataclasses.replace(f, include_earlier=False))))

    base = f"/console/calllists/{call_list['id']}" if on_list else "/console/leads"
    title = str(call_list.get("name") or "Call list") if on_list else "Master list"
    return _render("leads.html", title=title, active="calllists" if on_list else "leads",
                   csrf=csrf, notice=notice, view=view, tab=tab, rows=shown, counts=counts,
                   # A status nobody is in is not worth a tab; the board still
                   # shows every column, so the pipeline keeps its shape there.
                   tabs=[(k, label, counts.get(k, 0), href(tab=k)) for k, label in leads.TABS
                         if k in ("action", "all") or k == tab or counts.get(k, 0)],
                   table_href=href(view="table"), board_href=href(view="board"),
                   export_href=f"{base}/export.csv{href()}", base=base,
                   columns=leads.columns(shown), statuses=[(s.key, s.label) for s in leads.STATUSES],
                   operators=list(operators), options=leads.options(rows, operators, runs),
                   owner_links=owner_links, chips=chips, clear_href=href(leads.Filters(q=f.q, owner=f.owner)),
                   pain_pill=PAIN_PILL, f=f, call_list=call_list, saved=f.to_saved(),
                   describe=f.describe({str(b["batch_id"]): leads.run_label(b) for b in runs}),
                   total=len(narrowed), unowned=leads.UNOWNED)


def render_panel(*, row: Mapping[str, Any], notes: Mapping[str, Any], reasons: Sequence[str],
                 history: Sequence[Mapping[str, Any]], operators: Sequence[str] = (),
                 next_id: str = "", csrf: str) -> str:
    """The call panel for one lead: a fragment, dropped into the list's dialog."""
    from app import painpoint
    from app.console import leads

    outcomes = [(s.key, s.label) for s in leads.STATUSES if s.key not in ("new", "do_not_contact")]
    ctx = dict(r=row, notes=notes, reasons=list(reasons), history=list(history),
               outcomes=outcomes, operators=list(operators), next_id=next_id, csrf=csrf,
               pain_choices=painpoint.CHOICES, pain_labels=painpoint.LABELS, pain_pill=PAIN_PILL,
               unowned=leads.UNOWNED,
               stops=", ".join(leads.STATUS_LABELS[k] for k, _ in outcomes if k in leads.STOPS_EMAIL))
    _register_globals()
    return _env.get_template("_panel.html").render(**ctx)


def render_call_lists(lists: Sequence[Mapping[str, Any]], *, csrf: str,
                      notice: tuple[str, str] | None = None) -> str:
    from app.console import leads

    return _render("calllists.html", title="Call lists", active="calllists", csrf=csrf, notice=notice,
                   lists=lists, statuses=[s for s in leads.STATUSES if s.key != "do_not_contact"])


def render_lead_lists(runs: Sequence[Mapping[str, Any]], *, csrf: str, markets: Sequence[str] = (),
                      notice: tuple[str, str] | None = None) -> str:
    """Where prospecting starts: the form that runs a city, and one row per
    run with what it found and how it split."""
    return _render("leadlists.html", title="Lead lists", active="leadlists", csrf=csrf, notice=notice,
                   runs=runs, markets=list(markets))
