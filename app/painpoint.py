"""A prospect's primary pain, for building call lists. Internal only.

Two buckets, named for what we would sell them:

  phone    the leak is after the click: nobody can book, text, or reach them
           after hours. The pitch is an answering and booking service.
  website  the leak is before the call: they are hard to find, or the site
           loses the homeowner on the way to the phone.

This label never reaches a contractor. The crawl cannot see a phone system,
so "phone" is a read of the site's booking signals, not a claim about their
voicemail; report copy keeps its own rules (app/checks/booked.py, B3).

Derived when an audit is scored and stored on the audit; a person can
override it on the deal, and the override wins.
"""

from __future__ import annotations

from typing import Mapping

from app.scoring import Score

PHONE = "phone"
WEBSITE = "website"

LABELS: dict[str, str] = {PHONE: "Phone / AI voicemail", WEBSITE: "Website"}
SHORT: dict[str, str] = {PHONE: "Phone", WEBSITE: "Website"}
CHOICES: tuple[tuple[str, str], ...] = (("auto", "Automatic"), (PHONE, LABELS[PHONE]),
                                        (WEBSITE, LABELS[WEBSITE]))

# The Booked checks that say "a homeowner cannot reach a person or a time
# without waiting": self-serve booking, a text option, after-hours coverage.
PHONE_CHECKS = frozenset({"B1", "B3", "B7"})


def derive(score: Score, failed: frozenset[str], *, has_website: bool = True) -> str | None:
    """PHONE, WEBSITE, or None when the audit cannot honestly say.

    Each section is read on one 0..1 scale (normalized over nominal), and only
    when that section was measured well enough to trust: a partial section is
    left out of the comparison rather than guessed at. `failed` holds the codes
    of checks that ran and failed, e.g. {"B3", "C2"}.
    """
    # No website on the Google profile: the plainest website pain there is,
    # and the reason nothing else on the site could be measured.
    if not has_website:
        return WEBSITE
    # Every way to reach them without a callback failed: the phone pitch,
    # whatever the site scores.
    if PHONE_CHECKS <= failed:
        return PHONE

    def share(name: str) -> float | None:
        section = score.sections.get(name)
        if section is None or section.partial or section.available <= 0 or section.nominal <= 0:
            return None
        return section.normalized / section.nominal

    booked = share("booked")
    site = [s for s in (share("found"), share("chosen")) if s is not None]
    if booked is None or not site:
        return None  # too little measured on one side to say which leaks
    # The weaker half. A tie goes to the phone, the quicker fix.
    return PHONE if booked <= min(site) else WEBSITE


def safe_derive(score: Score, failed: frozenset[str], *, has_website: bool = True) -> str | None:
    """derive(), but an audit never fails over a call-list label."""
    try:
        return derive(score, failed, has_website=has_website)
    except Exception:  # noqa: BLE001 - a label is additive, never fatal
        return None


def effective(audit_pain: str | None, override: str | None) -> tuple[str | None, bool]:
    """(pain, overridden). A person's call beats the rule."""
    if override in LABELS:
        return override, True
    return (audit_pain if audit_pain in LABELS else None), False


def failed_codes(statuses: Mapping[str, str]) -> frozenset[str]:
    from app.status import FAIL

    return frozenset(code for code, status in statuses.items() if status == FAIL)
