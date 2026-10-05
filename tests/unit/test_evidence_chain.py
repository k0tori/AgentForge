"""Tests for the criterion↔measurement evidence chain (批次 6.3).

The property that matters: a criterion that *declares* a mechanical check must
not be able to contradict the measurement.  Default-FAIL already makes a
criterion start at FAIL; this makes the flip to PASS mean something, which is
what 缺陷 15 was missing — criteria satisfied on paper while the code raised
`ImportError`.

The second property is the asymmetry: a **contradiction** demotes PASS to FAIL,
an **unsupported** PASS does not.  That line is deliberate and pinned here.
"""

from __future__ import annotations

from src.harness.evaluation.evidence import (
    CONTRADICTION,
    UNSUPPORTED,
    check_evidence_chain,
    enforce_evidence_chain,
    format_issues,
)


def _sensors(*, failed: int = 0, exit_code: int = 0, failed_tests: list[str] | None = None) -> dict:
    return {
        "tests": {
            "passed": 10,
            "failed": failed,
            "exit_code": exit_code,
            "failed_tests": failed_tests or [],
        }
    }


def _criterion(cid: str, status: str, verification: dict | None = None, evidence: str = "") -> dict:
    return {
        "id": cid,
        "description": "…",
        "status": status,
        "evidence": evidence,
        "verification": verification,
    }


# ---------------------------------------------------------------------------
# Contradictions — these demote
# ---------------------------------------------------------------------------


def test_pass_on_a_red_suite_is_demoted():
    """The 缺陷 15 shape: everything PASS on paper while the suite is red."""
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]

    corrected, issues = enforce_evidence_chain(contract, _sensors(failed=3, exit_code=1))

    assert corrected[0]["status"] == "FAIL"
    assert "[evidence chain]" in corrected[0]["evidence"]
    assert [i.kind for i in issues] == [CONTRADICTION]


def test_a_collection_error_is_not_green():
    """`0 passed / 0 failed / exit 4` is a broken suite, not a passing one.

    Counting only failures would score a collection error as success — the same
    trap that made `run_tests`'s exit code worth surfacing in the first place.
    """
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]

    corrected, _ = enforce_evidence_chain(contract, _sensors(failed=0, exit_code=4))

    assert corrected[0]["status"] == "FAIL"


def test_pass_on_a_failed_bound_test_is_demoted():
    contract = [
        _criterion(
            "s1c1",
            "PASS",
            {"type": "tests", "node_ids": ["tests/test_tag.py::test_unique"]},
        )
    ]
    sensors = _sensors(failed=1, exit_code=1, failed_tests=["tests/test_tag.py::test_unique"])

    corrected, issues = enforce_evidence_chain(contract, sensors)

    assert corrected[0]["status"] == "FAIL"
    assert "test_unique" in issues[0].detail


def test_pass_when_the_suite_cannot_be_collected_is_demoted():
    contract = [_criterion("mandatory-app-runs", "PASS", {"type": "collects"})]

    corrected, issues = enforce_evidence_chain(contract, _sensors(exit_code=4))

    assert corrected[0]["status"] == "FAIL"
    assert issues[0].kind == CONTRADICTION


def test_fail_on_a_green_suite_is_also_a_contradiction():
    """The reverse direction is narrow but real — the measurement says PASS."""
    contract = [_criterion("mandatory-tests-pass", "FAIL", {"type": "suite"})]

    _corrected, issues = enforce_evidence_chain(contract, _sensors())

    assert [i.kind for i in issues] == [CONTRADICTION]
    assert "green" in issues[0].detail


# ---------------------------------------------------------------------------
# Non-contradictions
# ---------------------------------------------------------------------------


def test_pass_on_a_green_suite_is_fine():
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]

    corrected, issues = enforce_evidence_chain(contract, _sensors())

    assert corrected[0]["status"] == "PASS"
    assert issues == []


def test_an_unsupported_pass_is_reported_but_not_demoted():
    """Only a *contradiction* demotes.

    Demoting an unsupported PASS would mean the harness decides a criterion
    failed because of how the evidence was formatted — a different claim from
    "the evidence contradicts the result", and one that would fail a run for a
    presentation reason.
    """
    contract = [_criterion("s1c1", "PASS", {"type": "inspection"}, evidence="")]

    corrected, issues = enforce_evidence_chain(contract, _sensors())

    assert corrected[0]["status"] == "PASS"
    assert [i.kind for i in issues] == [UNSUPPORTED]


def test_a_judged_pass_with_written_evidence_is_not_flagged():
    contract = [_criterion("s1c1", "PASS", {"type": "inspection"}, evidence="Read src/models/tag.py")]

    assert check_evidence_chain(contract, _sensors()) == []


def test_a_mechanical_claim_with_no_sensor_output_is_unsupported_not_a_pass():
    """'Could not check' must not read as 'checked and fine'."""
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]

    corrected, issues = enforce_evidence_chain(contract, {})

    assert corrected[0]["status"] == "PASS"  # not demoted — nothing contradicted it
    assert [i.kind for i in issues] == [UNSUPPORTED]


def test_tests_verification_without_node_ids_is_unsupported():
    contract = [_criterion("s1c1", "PASS", {"type": "tests", "node_ids": []})]

    _corrected, issues = enforce_evidence_chain(contract, _sensors())

    assert [i.kind for i in issues] == [UNSUPPORTED]


def test_a_criterion_without_any_verification_falls_back_to_evidence():
    """Legacy criteria (no `verification` key) still work."""
    with_evidence = [_criterion("s1c1", "PASS", None, evidence="checked by reading")]
    without = [_criterion("s1c1", "PASS", None, evidence="")]

    assert check_evidence_chain(with_evidence, _sensors()) == []
    assert [i.kind for i in check_evidence_chain(without, _sensors())] == [UNSUPPORTED]


def test_fail_statuses_without_verification_are_never_flagged():
    """FAIL is the default and needs no justification."""
    contract = [_criterion("s1c1", "FAIL", None, evidence="")]

    assert check_evidence_chain(contract, _sensors()) == []


# ---------------------------------------------------------------------------
# Mechanics
# ---------------------------------------------------------------------------


def test_enforce_returns_the_same_object_when_nothing_is_contradicted():
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]

    corrected, _issues = enforce_evidence_chain(contract, _sensors())

    assert corrected is contract


def test_enforce_does_not_mutate_the_input():
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]

    enforce_evidence_chain(contract, _sensors(failed=1, exit_code=1))

    assert contract[0]["status"] == "PASS"


def test_format_issues_is_readable():
    contract = [_criterion("mandatory-tests-pass", "PASS", {"type": "suite"})]
    _corrected, issues = enforce_evidence_chain(contract, _sensors(failed=1, exit_code=1))

    text = format_issues(issues)

    assert "mandatory-tests-pass" in text
    assert CONTRADICTION in text


def test_format_issues_handles_the_empty_case():
    assert format_issues([]) == "(no evidence-chain findings)"
