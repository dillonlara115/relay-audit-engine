"""The one email this service sends on its own.

Rule 4 (as amended Dec 3, 2026): a person sends every outreach message. The
single exception is the self-serve check, where the recipient is the person
who typed their own address into the form and asked for their link. This
module sends exactly that: one message, to one address, carrying one link.
It has no other function, and app/public/selfserve.py is its only caller;
tests/test_public.py pins both.

Resend's HTTP API, no SDK, so the guard against mail libraries stands.
"""

from __future__ import annotations

from html import escape

import httpx

from app.config import get_config

ENDPOINT = "https://api.resend.com/emails"


class MailUnavailable(RuntimeError):
    """Not configured, or the provider refused."""


def configured() -> bool:
    return bool(get_config().resend_api_key)


def send_report_link(*, to: str, business: str, url: str,
                     client: httpx.Client | None = None) -> str:
    """Send the requester their own checklist link. Returns the provider id."""
    cfg = get_config()
    if not cfg.resend_api_key:
        raise MailUnavailable("RESEND_API_KEY is not set")
    subject = f"Your website check for {business}"
    text = (f"Here is the website check you ran for {business}:\n\n{url}\n\n"
            "It lists what a homeowner runs into on your site and your Google listing, "
            "and what is already working. The link keeps working, so you can come back to it.\n\n"
            "Relay for Roofers\n\n"
            "You are getting this because this address was entered on the check form. "
            "We will not email you again unless you reply.")
    html = (f"<p>Here is the website check you ran for <strong>{escape(business)}</strong>:</p>"
            f'<p><a href="{escape(url)}">{escape(url)}</a></p>'
            "<p>It lists what a homeowner runs into on your site and your Google listing, "
            "and what is already working. The link keeps working, so you can come back to it.</p>"
            "<p>Relay for Roofers</p>"
            '<p style="font-size:12px;color:#6b645b">You are getting this because this address was '
            "entered on the check form. We will not email you again unless you reply.</p>")
    body = {"from": cfg.self_serve_from, "to": [to], "subject": subject, "text": text, "html": html}
    if cfg.outreach_mailbox:
        body["reply_to"] = cfg.outreach_mailbox
    owned = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(20.0))
    try:
        r = http.post(ENDPOINT, json=body, headers={"Authorization": f"Bearer {cfg.resend_api_key}"})
    except httpx.HTTPError as exc:
        raise MailUnavailable(f"{type(exc).__name__}: {exc}") from exc
    finally:
        if owned:
            http.close()
    if r.status_code >= 300:
        raise MailUnavailable(f"provider answered {r.status_code}: {r.text[:200]}")
    return str((r.json() or {}).get("id") or "")
