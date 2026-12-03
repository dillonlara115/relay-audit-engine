"""The free self-serve check's pages. Public: no session, no console.

  GET  /check               the form (also "/" on the self-serve hostname)
  POST /check               Turnstile, then a Google lookup; shows the listings
  GET  /check/{id}          pick a listing, watch it run, or read the checklist
  POST /check/{id}/run      start the audit for the picked listing, once

Nothing here sends anything a person did not ask for: the only email is the
requester's own link, sent by the job to the address they typed.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Form, Request, Response
from fastapi.responses import RedirectResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app import jobs
from app.config import get_config
from app.copy_rules import contains_forbidden_dash
from app.public import selfserve
from app.store import firestore as store

router = APIRouter()
log = logging.getLogger("relay.public")

_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"),
                   autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
_HEADERS = {"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer"}


def _page(template: str, status: int = 200, **ctx: Any) -> Response:
    cfg = get_config()
    ctx.setdefault("site_key", cfg.turnstile_site_key)
    ctx.setdefault("contact_url", cfg.self_serve_contact_url or
                   (f"mailto:{cfg.outreach_mailbox}" if cfg.outreach_mailbox else ""))
    html = _env.get_template(template).render(**ctx)
    if contains_forbidden_dash(html):  # the copy rule holds on public pages too
        log.error("forbidden dash on public page %s", template)
        html = _env.get_template("problem.html").render(message="Something went wrong on our end. Try again shortly.")
    return Response(html, status_code=status, media_type="text/html; charset=utf-8", headers=_HEADERS)


def _client_ip(request: Request) -> str:
    raw = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    return raw or (request.client.host if request.client else "")


def start_page(request: Request) -> Response:
    return _page("start.html")


@router.get("/check")
async def check_form(request: Request) -> Response:
    return start_page(request)


@router.post("/check")
async def check_search(request: Request, business: str = Form(""), town: str = Form(""),
                       email: str = Form("")) -> Response:
    """Turnstile first, then the caps, then one Google lookup."""
    from app.tools import turnstile
    from app.tools.places import find_business

    form = await request.form()
    business = " ".join(business.split())[:120]
    town = " ".join(town.split())[:80]
    email = email.strip()[:254]
    keep = {"business": business, "town": town, "email": email}
    if not business or not town:
        return _page("start.html", 400, error="Enter your business name and the town you work from.", **keep)
    if not selfserve.valid_email(email):
        return _page("start.html", 400, error="Enter an email address we can send your link to.", **keep)
    ip = _client_ip(request)
    if not await asyncio.to_thread(turnstile.verify, str(form.get("cf-turnstile-response") or ""), ip):
        return _page("start.html", 400, error="Please complete the check that you are a person, then try again.", **keep)

    who = selfserve.ip_hash(ip)
    full = await asyncio.to_thread(store.take_self_serve_slot, selfserve.today(), who, kind="search",
                                   total_cap=selfserve.SEARCHES_PER_DAY,
                                   per_ip_cap=selfserve.SEARCHES_PER_VISITOR)
    if full:
        return _page("start.html", 429, error="We have had a lot of checks today. Please try again tomorrow.", **keep)
    query = f"{business} {town}"
    try:
        found = await find_business(query)
    except Exception as exc:  # noqa: BLE001
        log.warning("self-serve lookup failed: %s", exc)
        return _page("start.html", 503, error="Google Maps did not answer. Try again in a minute.", **keep)
    roofers = [r for r in found if selfserve.is_roofer(r)][:6]
    if not roofers:
        return _page("start.html", 404, error=("We could not find a roofing company by that name on Google. "
                                               "Try the name exactly as it appears on your Google listing."), **keep)
    rid = selfserve.new_request_id()
    await asyncio.to_thread(store.create_self_serve, rid, {
        "status": "picking", "query": query, "email": email, "ip_hash": who,
        "matches": [selfserve.match_view(r) for r in roofers]})
    return RedirectResponse(f"/check/{rid}", status_code=303)


@router.get("/check/{request_id}")
async def check_status(request_id: str, request: Request) -> Response:
    if not selfserve.valid_id(request_id):
        return _page("problem.html", 404, message="That link is not one of ours.")
    req = await asyncio.to_thread(store.get_self_serve, request_id)
    if req is None:
        return _page("problem.html", 404, message="That link is not one of ours.")
    status = req.get("status")
    if status == "picking":
        if selfserve.expired(req):
            return _page("problem.html", 410, message="That search has expired. Start a new check.", restart=True)
        return _page("pick.html", rid=request_id, matches=req.get("matches") or [])
    if status in ("queued", "running"):
        return _page("progress.html", rid=request_id, name=_name(req), refresh=True)
    if status == "done" and req.get("audit_id"):
        def load() -> Any:
            prospect = store.get_prospect(str(req.get("place_id") or "")) or {}
            checks = store.audit_checks(str(req["audit_id"]))
            defs = {d["code"]: d for d in store.all_check_defs()}
            return (prospect, selfserve.checklist(checks, defs, city=str(prospect.get("city") or "")),
                    _screenshot(str(req["audit_id"])))
        prospect, content, shot = await asyncio.to_thread(load)
        return _page("result.html", rid=request_id, prospect=prospect, content=content,
                     emailed=bool(req.get("emailed_at")), email=req.get("email") or "",
                     link=selfserve.link_for(request_id) or f"/check/{request_id}",
                     no_site=not prospect.get("website_url"), shot=shot)
    return _page("problem.html", 200, message=("We could not finish checking this one. Nothing was charged to you, "
                                               "and we have been told. You can start a new check."), restart=True)


def _screenshot(audit_id: str) -> str:
    """A short-lived link to the phone screenshot the audit took, or "".
    Signed per page load, like the report's."""
    from app.store import evidence as evidence_store

    try:
        rows = evidence_store.audit_evidence(audit_id)
        path = next((r.get("gcs_path") for r in rows if r.get("kind") == "screenshot" and r.get("gcs_path")), "")
        return evidence_store.signed_url(path) if path else ""
    except Exception:  # noqa: BLE001 - the checklist stands without the picture
        return ""


def _name(req: dict[str, Any]) -> str:
    pid = req.get("place_id")
    return next((m.get("name") for m in req.get("matches") or [] if m.get("place_id") == pid), "your business")


@router.post("/check/{request_id}/run")
async def check_run(request_id: str, place_id: str = Form("")) -> Response:
    """Start the audit for the picked listing. Single use: the claim moves the
    request out of picking, so a second press runs nothing."""
    from app.tools.places import find_business
    from app.tools.pubsub import publish_job

    if not selfserve.valid_id(request_id):
        return _page("problem.html", 404, message="That link is not one of ours.")
    req = await asyncio.to_thread(store.get_self_serve, request_id)
    if req is None:
        return _page("problem.html", 404, message="That link is not one of ours.")
    back = RedirectResponse(f"/check/{request_id}", status_code=303)
    if req.get("status") != "picking":
        return back
    if selfserve.expired(req):
        return _page("problem.html", 410, message="That search has expired. Start a new check.", restart=True)
    if place_id not in {m.get("place_id") for m in req.get("matches") or []}:
        return _page("pick.html", 400, rid=request_id, matches=req.get("matches") or [],
                     error="Pick one of the listings below.")
    # The listing again from the (cached) lookup: nothing about the business
    # comes from the browser but its id.
    try:
        record = next((r for r in await find_business(str(req.get("query") or ""))
                       if r.place_id == place_id), None)
    except Exception:  # noqa: BLE001
        record = None
    if record is None:
        return _page("problem.html", 503, message="Google Maps did not answer. Try again in a minute.", restart=True)

    email = str(req.get("email") or "")
    have = await asyncio.to_thread(store.get_prospect, place_id) or {}
    if await asyncio.to_thread(selfserve.suppressed, place_id, email=email, prospect={**have, "domain": record.domain,
                                                                                      "gbp_phone": record.gbp_phone}):
        return _page("problem.html", 200, message=("We cannot run this check online. Email us and a person will "
                                                   "help."), contact=True)
    reuse = await asyncio.to_thread(selfserve.recent_audit, place_id)
    if not reuse:
        cfg = get_config()
        full = await asyncio.to_thread(store.take_self_serve_slot, selfserve.today(), str(req.get("ip_hash") or ""),
                                       kind="audit", total_cap=cfg.self_serve_daily_cap,
                                       per_ip_cap=cfg.self_serve_ip_cap)
        if full:
            return _page("problem.html", 429, message=("We have run all the checks we can today. Please come back "
                                                       "tomorrow."), restart=False)
    if not await asyncio.to_thread(store.claim_self_serve, request_id, place_id=place_id):
        return back
    await asyncio.to_thread(selfserve.save_lead, record, email=email, request_id=request_id)
    job_id = await asyncio.to_thread(jobs.create, jobs.KIND_SELF_SERVE, {"request_id": request_id},
                                     label=f"Self-serve check: {record.business_name}", created_by="self-serve")
    try:
        await asyncio.to_thread(publish_job, job_id, jobs.KIND_SELF_SERVE)
    except Exception as exc:  # noqa: BLE001 - the page says so rather than spinning forever
        await asyncio.to_thread(jobs.fail, job_id, f"could not queue: {exc}")
        await asyncio.to_thread(store.update_self_serve, request_id, {"status": "failed", "error": "could not queue"})
    await asyncio.to_thread(store.update_self_serve, request_id, {"job_id": job_id})
    return back
