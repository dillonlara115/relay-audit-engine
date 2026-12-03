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
    def boom(score, failed):
        raise ZeroDivisionError

    monkeypatch.setattr(painpoint, "derive", boom)
    assert painpoint.safe_derive(compute([]), frozenset()) is None


def test_failed_codes_are_only_the_failures():
    assert painpoint.failed_codes({"B1": "fail", "B3": "pass", "C2": "skipped", "F1": "fail"}) == {"B1", "F1"}


def test_the_label_is_internal_vocabulary_a_public_payload_may_not_carry():
    from app.report.data import forbidden_terms_in

    assert forbidden_terms_in('{"pain_point": "phone"}') == ["pain_point"]
    assert forbidden_terms_in(painpoint.LABELS[painpoint.PHONE]) == ["ai voicemail"]
