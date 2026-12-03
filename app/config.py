"""Configuration. Fails fast at boot on any missing required variable.

Required-ness is per entry point, not global: the CLI sweep needs Places and
Firestore, the audit worker needs the renderer and PageSpeed. Ask for what you
need with `require()` rather than demanding the whole file up front, so day-one
work is not blocked by a Friday variable.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(REPO_ROOT / ".env")


class ConfigError(RuntimeError):
    """A required configuration value is missing or unusable."""


def _str(name: str, default: str = "") -> str:
    return (os.getenv(name) or default).strip()


def _str_unless_set(name: str, default: str) -> str:
    """The default only when the variable is absent. An explicitly empty value
    is a choice and stays empty."""
    value = os.getenv(name)
    return default if value is None else value.strip()


def _int(name: str, default: int) -> int:
    raw = _str(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _float(name: str, default: float) -> float:
    raw = _str(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _bool(name: str, default: bool) -> bool:
    raw = _str(name).upper()
    if not raw:
        return default
    return raw in {"1", "TRUE", "YES", "ON"}


@dataclass(frozen=True)
class Config:
    # Vertex / model
    use_vertexai: bool = field(default_factory=lambda: _bool("GOOGLE_GENAI_USE_VERTEXAI", True))
    project: str = field(default_factory=lambda: _str("GOOGLE_CLOUD_PROJECT"))
    location: str = field(default_factory=lambda: _str("GOOGLE_CLOUD_LOCATION", "us-central1"))
    # The Gemini Flash models are served from the global endpoint. Keep this
    # separate from `location`, which is where Firestore, GCS and Cloud Run live.
    model_location: str = field(default_factory=lambda: _str("VERTEX_MODEL_LOCATION", "global"))
    gemini_model: str = field(default_factory=lambda: _str("GEMINI_MODEL", "gemini-3.8-flash"))
    google_api_key: str = field(default_factory=lambda: _str("GOOGLE_API_KEY"))

    # Firestore
    firestore_database: str = field(default_factory=lambda: _str("FIRESTORE_DATABASE", "(default)"))

    # Services
    renderer_url: str = field(default_factory=lambda: _str("RENDERER_URL"))
    renderer_shared_secret: str = field(default_factory=lambda: _str("RENDERER_SHARED_SECRET"))

    # External APIs
    places_api_key: str = field(default_factory=lambda: _str("GOOGLE_PLACES_API_KEY"))
    pagespeed_api_key: str = field(default_factory=lambda: _str("PAGESPEED_API_KEY"))
    meta_ads_access_token: str = field(default_factory=lambda: _str("META_ADS_ACCESS_TOKEN"))
    dataforseo_login: str = field(default_factory=lambda: _str("DATAFORSEO_LOGIN"))
    dataforseo_password: str = field(default_factory=lambda: _str("DATAFORSEO_PASSWORD"))

    # Storage
    gcs_evidence_bucket: str = field(default_factory=lambda: _str("GCS_EVIDENCE_BUCKET"))
    report_ip_salt: str = field(default_factory=lambda: _str("REPORT_IP_SALT"))

    # Crawl conduct. Defaults are the values in the criteria doc, section 8.
    crawl_user_agent: str = field(
        default_factory=lambda: _str(
            "CRAWL_USER_AGENT",
            "RelayAuditBot/1.0 (+https://relayforroofers.com/bot)",
        )
    )
    crawl_max_pages: int = field(default_factory=lambda: _int("CRAWL_MAX_PAGES", 25))
    crawl_requests_per_second: float = field(
        default_factory=lambda: _float("CRAWL_REQUESTS_PER_SECOND", 2.0)
    )
    crawl_concurrency_per_host: int = field(
        default_factory=lambda: _int("CRAWL_CONCURRENCY_PER_HOST", 2)
    )
    crawl_timeout_seconds: float = field(default_factory=lambda: _float("CRAWL_TIMEOUT_SECONDS", 15.0))

    max_concurrent_audits: int = field(default_factory=lambda: _int("MAX_CONCURRENT_AUDITS", 4))

    # Contact verification is DNS only: MX and A lookups, never a message. Off
    # leaves every discovered address at status "unknown" rather than guessing.
    verify_contacts: bool = field(default_factory=lambda: _bool("VERIFY_CONTACTS", True))

    # Reply ingestion. The OAuth client is the operator's own, and the stored
    # token carries gmail.readonly and nothing else: see app/tools/gmail.py.
    gmail_client_secrets: str = field(default_factory=lambda: _str("GMAIL_CLIENT_SECRETS"))
    gmail_token_path: str = field(default_factory=lambda: _str("GMAIL_TOKEN_PATH"))

    # The contractor-facing hostname, comma separated if there is more than one.
    # On it, the service serves the report and behaves as though nothing else
    # exists. Blank leaves the behaviour unchanged, so this is inert until the
    # domain is actually pointed here.
    public_report_host: str = field(default_factory=lambda: _str("PUBLIC_REPORT_HOST"))

    # The free self-serve check (app/public). Its own hostname, where "/" is
    # the form and nothing of the console exists. Turnstile keys come from the
    # Cloudflare dashboard; with no secret the form refuses every request, so
    # a misconfigured deploy costs nothing. Resend sends the one email a
    # requester asks for; with no key the link is shown on screen only.
    self_serve_host: str = field(default_factory=lambda: _str("SELF_SERVE_HOST"))
    turnstile_site_key: str = field(default_factory=lambda: _str("TURNSTILE_SITE_KEY"))
    turnstile_secret: str = field(default_factory=lambda: _str("TURNSTILE_SECRET"))
    resend_api_key: str = field(default_factory=lambda: _str("RESEND_API_KEY"))
    self_serve_from: str = field(default_factory=lambda: _str(
        "SELF_SERVE_FROM", "Relay for Roofers <audit@mail.relayforroofers.com>"))
    # New audits a day across everyone, and per visitor (hashed IP). A business
    # audited in the last reuse window is answered from that audit, free.
    self_serve_daily_cap: int = field(default_factory=lambda: _int("SELF_SERVE_DAILY_CAP", 25))
    self_serve_ip_cap: int = field(default_factory=lambda: _int("SELF_SERVE_IP_CAP", 3))
    self_serve_reuse_days: int = field(default_factory=lambda: _int("SELF_SERVE_REUSE_DAYS", 14))
    # Where the checklist's "talk to us" points. Blank falls back to a mailto
    # on OUTREACH_MAILBOX.
    self_serve_contact_url: str = field(default_factory=lambda: _str("SELF_SERVE_CONTACT_URL"))

    # Where `python -m app.cli smoke` points when no --url is given.
    smoke_base_url: str = field(default_factory=lambda: _str("SMOKE_BASE_URL"))

    # The last line of a drafted email. The operator's own name goes above it
    # by hand; this is the company line.
    # Unset means the default; set and empty means no signature line at all,
    # for a mailbox whose compliance footer already carries the company.
    outreach_signature: str = field(
        default_factory=lambda: _str_unless_set("OUTREACH_SIGNATURE", "Relay for Roofers"))
    # The address the console sends from, shown beside the Send button so the
    # operator knows whose mailbox it leaves. Display only; Gmail sets the real
    # From header from the connected account.
    outreach_mailbox: str = field(default_factory=lambda: _str("OUTREACH_MAILBOX"))
    # The name above the signature line. {{sender_name}} in the templates.
    outreach_sender_name: str = field(default_factory=lambda: _str("OUTREACH_SENDER_NAME"))
    # The people who work the master list, comma separated ("Dillon, Sam").
    # Owner is chosen from these; empty means the owner control is hidden.
    operators: tuple[str, ...] = field(default_factory=lambda: tuple(
        n.strip() for n in _str("OPERATORS").split(",") if n.strip()))
    # Emails the console will send in one UTC day before refusing. Criteria
    # section 7 puts target volume near a hundred a month.
    outreach_daily_cap: int = field(default_factory=lambda: _int("OUTREACH_DAILY_CAP", 40))
    # A hosted PNG for the HTML part's signature block. Empty means no logo.
    outreach_logo_url: str = field(default_factory=lambda: _str("OUTREACH_LOGO_URL"))
    # Quo (OpenPhone): the API key from workspace settings, the number texts
    # go out from in +1 form, the webhook signing key (whsec_...), and the
    # texts a person may send in one UTC day. See app/tools/quo.py.
    quo_api_key: str = field(default_factory=lambda: _str("QUO_API_KEY"))
    quo_from: str = field(default_factory=lambda: _str("QUO_FROM"))
    quo_webhook_key: str = field(default_factory=lambda: _str("QUO_WEBHOOK_KEY"))
    outreach_text_daily_cap: int = field(default_factory=lambda: _int("OUTREACH_TEXT_DAILY_CAP", 20))
    # Hunter (hunter.io): finds addresses published elsewhere on the web for a
    # prospect's domain. Searches run only when a person asks, and stop at the
    # monthly cap; 25 is the free plan. See app/tools/hunter.py.
    hunter_api_key: str = field(default_factory=lambda: _str("HUNTER_API_KEY"))
    hunter_monthly_cap: int = field(default_factory=lambda: _int("HUNTER_MONTHLY_CAP", 25))
    # Pages a technical crawl may fetch per site. DataForSEO bills per page.
    onpage_max_pages: int = field(default_factory=lambda: _int("DATAFORSEO_ONPAGE_MAX_PAGES", 100))
    # The cap when a site's robot check forces a crawl in a real browser, which
    # costs about thirty times as much per page: 50 pages is roughly $0.28.
    onpage_browser_max_pages: int = field(default_factory=lambda: _int("DATAFORSEO_ONPAGE_BROWSER_MAX_PAGES", 50))
    # Map searches one Local reach run may make. Each grid point is one paid
    # DataForSEO Maps search; a 7 by 7 grid is 49.
    reach_max_points: int = field(default_factory=lambda: _int("DATAFORSEO_REACH_MAX_POINTS", 49))

    # Pub/Sub
    pubsub_audit_topic: str = field(
        default_factory=lambda: _str("PUBSUB_AUDIT_TOPIC", "run-audit")
    )
    pubsub_audit_subscription: str = field(
        default_factory=lambda: _str("PUBSUB_AUDIT_SUBSCRIPTION", "run-audit-push")
    )
    pubsub_dead_letter_topic: str = field(
        default_factory=lambda: _str("PUBSUB_DEAD_LETTER_TOPIC", "run-audit-dlq")
    )
    pubsub_job_topic: str = field(
        default_factory=lambda: _str("PUBSUB_JOB_TOPIC", "run-job")
    )
    worker_shared_secret: str = field(default_factory=lambda: _str("WORKER_SHARED_SECRET"))
    # Separate from the Pub/Sub push token on purpose. That one is a machine
    # credential rotated without notice; this one is what a person types, so it
    # should be a password the operator picked, not a generated 40 character
    # token they have to look up in Secret Manager every time.
    console_password: str = field(
        default_factory=lambda: _str("CONSOLE_PASSWORD") or _str("WORKER_SHARED_SECRET")
    )

    def require(self, *names: str) -> None:
        """Raise unless every named attribute is set. Call at entry points."""
        missing = [name for name in names if not getattr(self, name)]
        if missing:
            env_names = ", ".join(_ENV_NAME.get(name, name.upper()) for name in missing)
            raise ConfigError(
                f"Missing required configuration: {env_names}. "
                "Copy .env.example to .env and fill these in."
            )


_ENV_NAME = {
    "project": "GOOGLE_CLOUD_PROJECT",
    "location": "GOOGLE_CLOUD_LOCATION",
    "model_location": "VERTEX_MODEL_LOCATION",
    "gemini_model": "GEMINI_MODEL",
    "google_api_key": "GOOGLE_API_KEY",
    "renderer_url": "RENDERER_URL",
    "renderer_shared_secret": "RENDERER_SHARED_SECRET",
    "places_api_key": "GOOGLE_PLACES_API_KEY",
    "pagespeed_api_key": "PAGESPEED_API_KEY",
    "meta_ads_access_token": "META_ADS_ACCESS_TOKEN",
    "dataforseo_login": "DATAFORSEO_LOGIN",
    "dataforseo_password": "DATAFORSEO_PASSWORD",
    "gcs_evidence_bucket": "GCS_EVIDENCE_BUCKET",
    "report_ip_salt": "REPORT_IP_SALT",
    "pubsub_audit_topic": "PUBSUB_AUDIT_TOPIC",
    "worker_shared_secret": "WORKER_SHARED_SECRET",
    "console_password": "CONSOLE_PASSWORD",
    "gmail_client_secrets": "GMAIL_CLIENT_SECRETS",
    "gmail_token_path": "GMAIL_TOKEN_PATH",
    "public_report_host": "PUBLIC_REPORT_HOST",
    "self_serve_host": "SELF_SERVE_HOST",
    "turnstile_site_key": "TURNSTILE_SITE_KEY",
    "turnstile_secret": "TURNSTILE_SECRET",
    "resend_api_key": "RESEND_API_KEY",
    "smoke_base_url": "SMOKE_BASE_URL",
    "outreach_signature": "OUTREACH_SIGNATURE",
    "outreach_mailbox": "OUTREACH_MAILBOX",
    "outreach_sender_name": "OUTREACH_SENDER_NAME",
    "outreach_daily_cap": "OUTREACH_DAILY_CAP",
    "outreach_logo_url": "OUTREACH_LOGO_URL",
    "quo_api_key": "QUO_API_KEY",
    "quo_from": "QUO_FROM",
    "quo_webhook_key": "QUO_WEBHOOK_KEY",
    "outreach_text_daily_cap": "OUTREACH_TEXT_DAILY_CAP",
    "hunter_api_key": "HUNTER_API_KEY",
    "hunter_monthly_cap": "HUNTER_MONTHLY_CAP",
    "onpage_max_pages": "DATAFORSEO_ONPAGE_MAX_PAGES",
}


@lru_cache(maxsize=1)
def get_config() -> Config:
    return Config()
