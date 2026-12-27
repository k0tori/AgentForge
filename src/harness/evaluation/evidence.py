"""Evidence chain for acceptance criteria (批次 6.3).

The problem this solves
-----------------------
Default-FAIL makes a criterion *start* at FAIL.  It does not make the flip to
PASS mean anything.  Until now a criterion went PASS because the Evaluator's LLM
wrote the word in free text, and nothing could contradict it — 缺陷 15 was
exactly that shape: a contract whose criteria were all satisfied *on paper* while
the produced code raised ``ImportError``.

So the flip becomes a chain.  A criterion may declare how it is checked
(``Criterion.verification``); when that declaration is mechanical, this module
verifies it against the sensor output.  A PASS the measurement contradicts is
**overridden back to FAIL**.

Two kinds of finding, and only one of them flips
------------------------------------------------
``contradiction``
    The declaration and the measurement disagree — e.g. a criterion bound to the
    test suite is marked PASS while the suite is red.  This flips to FAIL.  It is
    a fact, not a judgement.
``unsupported``
    A PASS with nothing behind it: no mechanical verification and no written
    evidence.  This is **reported, not flipped**.

That asymmetry is deliberate.  Flipping ``unsupported`` would mean the harness
decides a criterion failed because of how the evidence was *formatted*, which is
a different claim from "the evidence contradicts the result" — and it would make
a run fail for a presentation reason.  It is recorded in
``state["evidence_issues"]`` so it is visible in the report instead.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass

logger = logging.getLogger(__name__)

#: Verification types the harness can check without a human.
MECHANICAL_TYPES = frozenset({"suite", "tests", "collects"})

CONTRADICTION = "contradiction"
UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class EvidenceIssue:
    """One broken link in the chain."""

    criterion_id: str
    kind: str  # contradiction | unsupported
    detail: str

    def as_dict(self) -> dict:
        return asdict(self)


def _tests_sensor(sensor_results: dict) -> dict | None:
    """The ``run_tests`` sensor output, or ``None`` when it did not run."""
    tests = sensor_results.get("tests")
    return tests if isinstance(tests, dict) else None


def suite_green(sensor_results: dict) -> bool | None:
    """Whether the whole suite passed, or ``None`` when there is no measurement.

    ``exit_code`` is checked alongside the failure count on purpose: a
    collection error reports ``0 passed / 0 failed / exit 4``, and counting only
    failures would score that as a pass.
    """
    tests = _tests_sensor(sensor_results)
    if tests is None:
        return None
    # pytest can return zero when every collected test was skipped.
    passed = tests.get("passed")
    return type(passed) is int and passed > 0 and tests.get("failed") == 0 and tests.get("exit_code") == 0


def check_evidence_chain(contract: list[dict], sensor_results: dict) -> list[EvidenceIssue]:
    """Find criteria whose declared status the measurement contradicts.

    Never raises, and never mutates the contract — use
    :func:`enforce_evidence_chain` for that.
    """
    issues: list[EvidenceIssue] = []
    green = suite_green(sensor_results)
    tests = _tests_sensor(sensor_results)
    failed_tests = set((tests or {}).get("failed_tests") or [])

    for criterion in contract:
        cid = str(criterion.get("id", "?"))
        status = criterion.get("status")
        verification = criterion.get("verification") or {}
        kind = verification.get("type")
        evidence = (criterion.get("evidence") or "").strip()

        if status == "PASS":
            if kind == "suite":
                if green is False:
                    issues.append(
                        EvidenceIssue(
                            cid,
                            CONTRADICTION,
                            "marked PASS on the whole suite, but the sensor reports it failing "
                            f"({tests.get('failed')} failed, exit {tests.get('exit_code')})",
                        )
                    )
                elif green is None:
                    issues.append(
                        EvidenceIssue(cid, UNSUPPORTED, "bound to the suite, but no sensor output")
                    )
            elif kind == "tests":
                bound = set(verification.get("node_ids") or [])
                if not bound:
                    issues.append(
                        EvidenceIssue(cid, UNSUPPORTED, "verification 'tests' names no node_ids")
                    )
                elif bound & failed_tests:
                    issues.append(
                        EvidenceIssue(
                            cid,
                            CONTRADICTION,
                            f"marked PASS but bound tests failed: {sorted(bound & failed_tests)}",
                        )
                    )
                elif green is None:
                    issues.append(
                        EvidenceIssue(cid, UNSUPPORTED, "bound to tests, but no sensor output")
                    )
            elif kind == "collects":
                if tests is not None and tests.get("exit_code") not in (0, 1):
                    issues.append(
                        EvidenceIssue(
                            cid,
                            CONTRADICTION,
                            f"marked PASS but collection was not confirmed (exit {tests.get('exit_code')})",
                        )
                    )
            elif not evidence:
                issues.append(
                    EvidenceIssue(cid, UNSUPPORTED, "PASS with no mechanical check and no evidence")
                )

        elif status == "FAIL":
            # The reverse direction.  Kept narrow on purpose: claiming "this
            # should have been PASS" from a green suite is only safe when the
            # whole suite really is the thing that was bound.
            if kind == "suite" and green is True:
                issues.append(
                    EvidenceIssue(
                        cid,
                        CONTRADICTION,
                        "marked FAIL on the whole suite, but the sensor reports it green",
                    )
                )
            elif kind == "tests":
                bound = set(verification.get("node_ids") or [])
                if green is True and bound and not (bound & failed_tests):
                    issues.append(
                        EvidenceIssue(
                            cid,
                            CONTRADICTION,
                            f"marked FAIL but every bound test passed: {sorted(bound)}",
                        )
                    )

    return issues


def enforce_evidence_chain(
    contract: list[dict], sensor_results: dict
) -> tuple[list[dict], list[EvidenceIssue]]:
    """Apply :func:`check_evidence_chain` to the contract.

    Contradicted PASS criteria are demoted to FAIL.  ``unsupported`` findings are
    returned but do not change the contract.

    Returns the (possibly corrected) contract and every issue found.
    """
    issues = check_evidence_chain(contract, sensor_results)
    contradicted = {issue.criterion_id for issue in issues if issue.kind == CONTRADICTION}
    if not contradicted:
        return contract, issues

    corrected: list[dict] = []
    for criterion in contract:
        if criterion.get("id") in contradicted and criterion.get("status") == "PASS":
            detail = next(i.detail for i in issues if i.criterion_id == criterion.get("id"))
            logger.warning(
                "Evidence chain: criterion %s demoted PASS -> FAIL (%s)",
                criterion.get("id"),
                detail,
            )
            corrected.append({**criterion, "status": "FAIL", "evidence": f"[evidence chain] {detail}"})
        else:
            corrected.append(criterion)

    return corrected, issues


def format_issues(issues: list[EvidenceIssue]) -> str:
    """Render findings for a prompt or a report."""
    if not issues:
        return "(no evidence-chain findings)"
    return "\n".join(f"- [{i.kind}] {i.criterion_id}: {i.detail}" for i in issues)
