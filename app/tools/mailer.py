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


def send_report_link(*, to: str, business: str, url: str, fixes: int | None = None,
                     logo_url: str = "", client: httpx.Client | None = None) -> str:
    """Send the requester their own checklist link. Returns the provider id."""
    cfg = get_config()
    if not cfg.resend_api_key:
        raise MailUnavailable("RESEND_API_KEY is not set")
    subject = f"Your website check for {business} is ready"
    text, html = render(business=business, url=url, fixes=fixes, logo_url=logo_url)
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


# ── The message ───────────────────────────────────────────────────────────────
# Tables and inline styles: the only layout every mail client agrees on. The
# header is a text wordmark beside the mark, so a client that blocks images
# still shows who this is from. Brand tokens from CLAUDE.md.

ASPHALT, CHALK, ORANGE, INK2 = "#16120E", "#ECE6DC", "#F25C1F", "#5d564d"
_SANS = "'Work Sans', Helvetica, Arial, sans-serif"
_DISPLAY = "'PT Sans', 'Trebuchet MS', Helvetica, Arial, sans-serif"


def _found_line(fixes: int | None) -> str:
    if fixes is None:
        return "It lists what a homeowner runs into on your site and your Google listing, and what is already working."
    if fixes == 0:
        return "We did not find anything holding you back on what we checked. What is working is on the page."
    return (f"We found {fixes} thing{'s' if fixes != 1 else ''} a homeowner runs into that could be costing "
            "you calls, and what is already working.")


def render(*, business: str, url: str, fixes: int | None = None, logo_url: str = "") -> tuple[str, str]:
    """(plain text, HTML) for the requester's email."""
    found = _found_line(fixes)
    text = (f"Your website check for {business} is ready.\n\n{found}\n\nSee your results: {url}\n\n"
            "The link keeps working, so you can come back to it.\n\nRelay for Roofers\n\n"
            "You are getting this because this address was entered on the check form. "
            "We will not email you again unless you reply.")
    b, u = escape(business), escape(url, quote=True)
    logo = (f'<img src="{escape(logo_url, quote=True)}" width="36" height="36" alt="" '
            'style="display:block;border:0;width:36px;height:36px">') if logo_url else ""
    html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light"><title>Your website check is ready</title></head>
<body style="margin:0;padding:0;background:{CHALK}">
<div style="display:none;max-height:0;overflow:hidden">{escape(found)}</div>
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{CHALK}">
<tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:560px">
  <tr><td style="background:{ASPHALT};border-radius:10px 10px 0 0;padding:18px 24px">
    <table role="presentation" cellpadding="0" cellspacing="0"><tr>
      {f'<td style="padding-right:12px">{logo}</td>' if logo else ''}
      <td style="font-family:{_DISPLAY};font-size:15px;font-weight:700;letter-spacing:2px;color:{CHALK}">RELAY <span style="color:{ORANGE}">FOR ROOFERS</span></td>
    </tr></table>
  </td></tr>
  <tr><td style="background:#ffffff;padding:30px 24px 8px;border-left:6px solid {ORANGE}">
    <p style="margin:0 0 6px;font-family:{_DISPLAY};font-size:13px;font-weight:700;letter-spacing:1.5px;text-transform:uppercase;color:{ORANGE}">Your website check</p>
    <h1 style="margin:0 0 14px;font-family:{_DISPLAY};font-size:26px;line-height:1.2;color:{ASPHALT}">{b}</h1>
    <p style="margin:0 0 22px;font-family:{_SANS};font-size:16px;line-height:1.55;color:{ASPHALT}">{escape(found)}</p>
    <table role="presentation" cellpadding="0" cellspacing="0"><tr>
      <td style="background:{ORANGE};border-radius:6px">
        <a href="{u}" style="display:inline-block;padding:14px 26px;font-family:{_DISPLAY};font-size:17px;font-weight:700;color:#ffffff;text-decoration:none">See your results</a>
      </td></tr></table>
    <p style="margin:18px 0 22px;font-family:{_SANS};font-size:13px;line-height:1.5;color:{INK2}">Or open this link: <a href="{u}" style="color:{ORANGE};word-break:break-all">{escape(url)}</a><br>It keeps working, so you can come back to it.</p>
  </td></tr>
  <tr><td style="background:{ASPHALT};border-radius:0 0 10px 10px;padding:18px 24px;font-family:{_SANS};font-size:14px;line-height:1.5;color:{CHALK}">
    Want to know which fix would bring in the most jobs? Reply to this email and a person at Relay will walk you through it.
  </td></tr>
  <tr><td style="padding:16px 8px;font-family:{_SANS};font-size:12px;line-height:1.5;color:{INK2};text-align:center">
    Relay for Roofers helps residential roofers turn searches into booked jobs.<br>
    You are getting this because this address was entered on the check form. We will not email you again unless you reply.
  </td></tr>
</table>
</td></tr></table>
</body></html>"""
    return text, html
