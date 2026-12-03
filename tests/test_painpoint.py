"""The call-list pain bucket: who overrides whom, and that it never breaks an audit."""

from __future__ import annotations

from app import painpoint
from app.scoring import compute


def test_a_person_overrides_the_rule():
    assert painpoint.effective("phone", None) == ("phone", False)
    assert painpoint.effective("phone", "website") == ("website", True)
    assert painpoint.effective(None, None) == (None, False)
    assert painpoint.effective("nonsense", "also nonsense") == (None, False)


def test_safe_derive_never_raises(monkeypatch):
    def boom(score, failed, **kw):
        raise ZeroDivisionError

    monkeypatch.setattr(painpoint, "derive", boom)
    assert painpoint.safe_derive(compute([]), frozenset()) is None


def test_failed_codes_are_only_the_failures():
    assert painpoint.failed_codes({"B1": "fail", "B3": "pass", "C2": "skipped", "F1": "fail"}) == {"B1", "F1"}


def test_the_label_is_internal_vocabulary_a_public_payload_may_not_carry():
    from app.report.data import forbidden_terms_in

    assert forbidden_terms_in('{"pain_point": "phone"}') == ["pain_point"]
    assert forbidden_terms_in(painpoint.LABELS[painpoint.PHONE]) == ["ai voicemail"]


# ── The rule ──────────────────────────────────────────────────────────────────

from app.scoring import CheckOutcome  # noqa: E402


def _score(found: float, chosen: float, booked: float, *, unmeasured_booked: bool = False):
    """A score whose sections pass the given share of their points."""
    out = []
    for section, share, n in (("found", found, 10), ("chosen", chosen, 10), ("booked", booked, 10)):
        passed = round(share * n)
        for i in range(n):
            status = "pass" if i < passed else "fail"
            if section == "booked" and unmeasured_booked and i >= 2:
                status = "skipped"
            out.append(CheckOutcome(code=f"{section[0].upper()}{i}", section=section, status=status, points=3))
    return compute(out)


def test_a_leaky_booked_section_is_a_phone_pain():
    assert painpoint.derive(_score(0.9, 0.8, 0.3), frozenset()) == painpoint.PHONE


def test_a_weak_site_with_working_booking_is_a_website_pain():
    assert painpoint.derive(_score(0.3, 0.6, 0.9), frozenset()) == painpoint.WEBSITE


def test_no_way_to_reach_them_is_phone_even_when_the_site_is_weaker():
    assert painpoint.derive(_score(0.2, 0.2, 0.6), frozenset({"B1", "B3", "B7"})) == painpoint.PHONE
    assert painpoint.derive(_score(0.2, 0.2, 0.6), frozenset({"B1", "B3"})) == painpoint.WEBSITE


def test_a_tie_goes_to_the_phone():
    assert painpoint.derive(_score(0.5, 0.5, 0.5), frozenset()) == painpoint.PHONE


def test_a_partial_booked_section_says_nothing():
    score = _score(0.9, 0.9, 0.2, unmeasured_booked=True)
    assert score.partial and painpoint.derive(score, frozenset()) is None


def test_a_partial_site_section_is_left_out_not_the_whole_audit():
    """Measured on a Trinidad run: the search checks skipped, Found went
    partial, and every lead read as not known though Booked was measured."""
    out = []
    for i in range(10):
        out.append(CheckOutcome(code=f"F{i}", section="found", status="skipped" if i < 5 else "pass", points=3))
        out.append(CheckOutcome(code=f"C{i}", section="chosen", status="pass" if i < 8 else "fail", points=3))
        out.append(CheckOutcome(code=f"B{i}", section="booked", status="pass" if i < 3 else "fail", points=3))
    score = compute(out)
    assert score.sections["found"].partial and not score.sections["booked"].partial
    assert painpoint.derive(score, frozenset()) == painpoint.PHONE, "Booked 0.3 against Chosen 0.8"


def test_no_website_is_a_website_pain_even_with_nothing_measured():
    score = _score(0.0, 0.0, 0.0, unmeasured_booked=True)
    assert painpoint.derive(score, frozenset(), has_website=False) == painpoint.WEBSITE
