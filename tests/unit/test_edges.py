from __future__ import annotations

from src.config import settings
from src.workflow.edges import handle_escalation, handle_replan, route_after_evaluate


def test_all_pass_routes_to_end():
    """When all criteria PASS, route to end."""
    state = {
        "sprint_contract": [
            {"id": "c1", "status": "PASS"},
            {"id": "c2", "status": "PASS"},
        ],
        "retry_count": 0,
    }
    assert route_after_evaluate(state) == "end"


def test_fail_with_retries_routes_to_generate():
    """When criteria FAIL and retries remain, route to generate."""
    state = {
        "sprint_contract": [
            {"id": "c1", "status": "PASS"},
            {"id": "c2", "status": "FAIL"},
        ],
        "retry_count": 1,
    }
    assert route_after_evaluate(state) == "generate"


def test_fail_max_retries_routes_to_escalate():
    """When criteria FAIL and max retries exceeded, route to escalate."""
    state = {
        "sprint_contract": [
            {"id": "c1", "status": "FAIL"},
        ],
        "retry_count": 3,
    }
    assert route_after_evaluate(state) == "escalate"


def test_escalation_produces_error():
    """Escalation handler produces a structured error."""
    state = {
        "sprint_contract": [
            {"id": "c1", "description": "Create model", "status": "FAIL", "evidence": "not implemented"},
        ],
        "retry_count": 3,
    }
    result = handle_escalation(state)
    assert result["final_verdict"] == "FAIL"
    assert "Unresolved" in result["error"] or "unresolved" in result["error"].lower()


# ---------------------------------------------------------------------------
# Replan routing (docs/gap-closure-plan-2026-10-04.md, 缺陷 2 / 14)
# ---------------------------------------------------------------------------


def _failed_contract() -> list[dict]:
    return [{"id": "c1", "status": "FAIL"}, {"id": "c2", "status": "PASS"}]


def test_stuck_generator_routes_to_replan():
    """A stalled attempt must not be retried identically — it goes back to the Planner."""
    state = {
        "sprint_contract": _failed_contract(),
        "retry_count": 1,
        "generator_stuck": True,
        "replan_count": 0,
    }
    assert route_after_evaluate(state) == "replan"


def test_replan_budget_exhausted_falls_back_to_generate():
    """Once the replan budget is spent, routing degrades to the normal retry path."""
    state = {
        "sprint_contract": _failed_contract(),
        "retry_count": 1,
        "generator_stuck": True,
        "replan_count": settings.MAX_REPLANS,
    }
    assert route_after_evaluate(state) == "generate"


def test_replan_budget_exhausted_and_retries_gone_escalates():
    """Both budgets spent with a still-stalled Generator → escalate, not an infinite loop."""
    state = {
        "sprint_contract": _failed_contract(),
        "retry_count": settings.MAX_SPRINT_RETRIES,
        "generator_stuck": True,
        "replan_count": settings.MAX_REPLANS,
    }
    assert route_after_evaluate(state) == "escalate"


def test_all_pass_wins_over_stuck_flag():
    """Contract-level PASS/FAIL decides completion; the stuck flag must not override it."""
    state = {
        "sprint_contract": [{"id": "c1", "status": "PASS"}],
        "retry_count": 2,
        "generator_stuck": True,
        "replan_count": 0,
    }
    assert route_after_evaluate(state) == "end"


def test_handle_replan_resets_retry_budget_and_records_reason():
    """A replan gives the new plan a full retry budget and tells the Planner why."""
    state = {
        "sprint_contract": _failed_contract(),
        "retry_count": 3,
        "replan_count": 0,
        "generator_stuck": True,
        "writes_completed": 0,
        "loop_stop_reason": "stuck",
        "eval_feedback": "old feedback",
        "sprint_workspace": "/tmp/somewhere",
        "code_diff": "some diff",
    }
    result = handle_replan(state)

    assert result["retry_count"] == 0
    assert result["replan_count"] == 1
    assert result["generator_stuck"] is False
    assert result["eval_feedback"] is None
    assert result["sprint_workspace"] == ""
    assert "stuck" in result["replan_reason"]
    # the contract itself is untouched — only the Planner rewrites it
    assert result["sprint_contract"] == _failed_contract()
