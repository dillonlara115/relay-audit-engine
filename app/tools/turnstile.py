"""Cloudflare Turnstile: is the visitor a person.

The self-serve check costs real money per audit, so the form that starts one
is behind this. Verified server side on every submission; the token is single
use. With no secret configured, nothing verifies, so nothing runs: a deploy
missing its keys fails closed rather than open.
"""

from __future__ import annotations

import httpx

from app.config import get_config

VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def verify(token: str | None, remote_ip: str = "", *, client: httpx.Client | None = None) -> bool:
    secret = get_config().turnstile_secret
    if not secret or not token:
        return False
    data = {"secret": secret, "response": token[:2048]}
    if remote_ip:
        data["remoteip"] = remote_ip
    owned = client is None
    http = client or httpx.Client(timeout=httpx.Timeout(10.0))
    try:
        r = http.post(VERIFY_URL, data=data)
        return r.status_code == 200 and bool((r.json() or {}).get("success"))
    except (httpx.HTTPError, ValueError):
        return False
    finally:
        if owned:
            http.close()
