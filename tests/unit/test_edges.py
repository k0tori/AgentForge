from __future__ import annotations

from src.config import settings
from src.workflow.edges import (
    handle_escalation,
    handle_next_sprint,
    handle_replan,
    route_after_evaluate,
)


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


def test_passing_sprint_advances_when_later_criteria_exist():
    """A passing sprint with later sprint_id criteria moves forward instead of publishing."""
    state = {
        "sprint_contract": [
            {"id": "c1", "sprint_id": 1, "status": "PASS"},
            {"id": "c2", "sprint_id": 2, "status": "FAIL"},
        ],
        "current_sprint": 1,
        "retry_count": 0,
        "sensors_passed": True,
    }
    assert route_after_evaluate(state) == "next_sprint"


def test_last_sprint_routes_to_end():
    state = {
        "sprint_contract": [
            {"id": "c1", "sprint_id": 1, "status": "PASS"},
            {"id": "c2", "sprint_id": 2, "status": "PASS"},
        ],
        "current_sprint": 2,
        "retry_count": 0,
        "sensors_passed": True,
    }
    assert route_after_evaluate(state) == "end"


def test_empty_contract_escalates():
    """An empty contract must not count as all-pass."""
    state = {"sprint_contract": [], "retry_count": 0}
    assert route_after_evaluate(state) == "escalate"


def test_sensor_failure_retries_even_if_criteria_pass():
    """pytest/ruff failure blocks a merge while retries remain."""
    state = {
        "sprint_contract": [{"id": "c1", "status": "PASS"}],
        "retry_count": 0,
        "sensors_passed": False,
    }
    assert route_after_evaluate(state) == "generate"


def test_agent_error_escalates_instead_of_merging():
    """A node error must not take the merge path."""
    state = {
        "sprint_contract": [{"id": "c1", "status": "PASS"}],
        "retry_count": 0,
        "error": "PlannerAgent failed: bad json",
    }
    assert route_after_evaluate(state) == "escalate"


def test_next_sprint_keeps_workspace_and_resets_retries():
    state = {
        "sprint_contract": [
            {"id": "c1", "sprint_id": 1, "status": "PASS", "evidence": "done"},
            {"id": "c2", "sprint_id": 2, "status": "FAIL", "evidence": "stale"},
        ],
        "current_sprint": 1,
        "retry_count": 2,
        "sprint_workspace": "/tmp/agentforge_keep",
        "eval_feedback": "old",
    }
    result = handle_next_sprint(state)
    assert result["current_sprint"] == 2
    assert result["retry_count"] == 0
    assert result["preserve_workspace"] is True
    assert result["sprint_workspace"] == "/tmp/agentforge_keep"
    assert result["eval_feedback"] is None
    assert result["sprint_contract"][1]["evidence"] == ""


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


def test_handle_replan_rolls_the_codebase_back_to_the_task_origin(tmp_path):
    """Without a rollback the new plan re-runs Sprint 1 on a completed codebase."""
    from src.harness.workspace import SprintWorkspace

    codebase = tmp_path / "toy"
    (codebase / "src").mkdir(parents=True)
    (codebase / "src" / "note.py").write_text("ORIGINAL = True\n", encoding="utf-8")

    task_id = "replan-rollback-test"
    workspace = SprintWorkspace(str(codebase), task_id, 1)
    workspace.ensure_origin_snapshot()

    # simulate sprints 1..N merging their work as checkpoints
    (codebase / "src" / "tag.py").write_text("NEW = True\n", encoding="utf-8")
    (codebase / "src" / "note.py").write_text("MUTATED = True\n", encoding="utf-8")

    result = handle_replan({
        "codebase_path": str(codebase),
        "task_id": task_id,
        "current_sprint": 3,
        "total_sprints": 5,
        "retry_count": 3,
        "replan_count": 0,
        "writes_completed": 0,
        "loop_stop_reason": "iteration_budget",
    })

    assert result["codebase_rolled_back"] is True
    assert not (codebase / "src" / "tag.py").exists(), "merged work must be rolled back"
    assert (codebase / "src" / "note.py").read_text(encoding="utf-8") == "ORIGINAL = True\n"
    assert result["current_sprint"] == 1, "sprint pointer restarts, now that the code is clean"
    workspace.discard_origin()


def test_handle_replan_without_snapshot_reports_it(tmp_path):
    """No snapshot → no rollback, and the state must say so rather than pretend."""
    codebase = tmp_path / "toy"
    codebase.mkdir()

    result = handle_replan({
        "codebase_path": str(codebase),
        "task_id": "no-such-task-id",
        "current_sprint": 2,
        "replan_count": 0,
    })

    assert result["codebase_rolled_back"] is False


# ---------------------------------------------------------------------------
# Multi-sprint progression (缺陷 1)
# ---------------------------------------------------------------------------


def _two_sprint_plan() -> list[dict]:
    return [
        {"id": 1, "description": "models", "dependencies": [],
         "criteria": [{"id": "s1c1", "description": "Tag model exists", "status": "FAIL", "evidence": ""}]},
        {"id": 2, "description": "router", "dependencies": [1],
         "criteria": [{"id": "s2c1", "description": "Tag router exists", "status": "FAIL", "evidence": ""}]},
    ]


def _passing(criteria: list[dict]) -> list[dict]:
    return [{**c, "status": "PASS"} for c in criteria]


def test_passing_intermediate_sprint_routes_to_next_sprint():
    """A passed sprint with more work left must advance, not end the task."""
    plan = _two_sprint_plan()
    state = {
        "plan": plan,
        "sprint_contract": _passing(plan[0]["criteria"]),
        "current_sprint": 1,
        "total_sprints": 2,
        "retry_count": 0,
    }
    assert route_after_evaluate(state) == "next_sprint"


def test_passing_final_sprint_routes_to_end():
    """The last sprint passing is what actually completes the task."""
    plan = _two_sprint_plan()
    state = {
        "plan": plan,
        "sprint_contract": _passing(plan[1]["criteria"]),
        "current_sprint": 2,
        "total_sprints": 2,
        "retry_count": 0,
    }
    assert route_after_evaluate(state) == "end"


def test_empty_contract_never_counts_as_pass():
    """`all([])` is True — an empty contract must not silently merge the workspace."""
    state = {
        "sprint_contract": [],
        "current_sprint": 1,
        "total_sprints": 1,
        "retry_count": 0,
    }
    assert route_after_evaluate(state) == "escalate"


def test_handle_next_sprint_advances_and_loads_next_criteria():
    """The contract must follow the sprint pointer, or the two fall out of sync."""
    plan = _two_sprint_plan()
    state = {
        "plan": plan,
        "sprint_contract": _passing(plan[0]["criteria"]),
        "current_sprint": 1,
        "total_sprints": 2,
        "retry_count": 3,
        "generator_stuck": True,
        "eval_feedback": "old",
        "sprint_workspace": "/tmp/x",
        "code_diff": "old diff",
    }
    result = handle_next_sprint(state)

    assert result["current_sprint"] == 2
    assert [c["id"] for c in result["sprint_contract"]] == ["s2c1"]
    assert result["retry_count"] == 0, "the new sprint gets a fresh retry budget"
    assert result["generator_stuck"] is False
    assert result["eval_feedback"] is None
    assert result["sprint_workspace"] == state["sprint_workspace"]
    assert result["preserve_workspace"] is True
    assert result["code_diff"] == ""


def test_handle_next_sprint_without_criteria_escalates_next_round():
    """A missing contract for the next sprint is a dead end, not a free pass."""
    state = {
        "plan": [{"id": 1, "description": "a", "dependencies": [], "criteria": []}],
        "sprint_contract": [],
        "current_sprint": 1,
        "total_sprints": 2,
    }
    result = handle_next_sprint(state)

    assert result["current_sprint"] == 2
    assert result["sprint_contract"] == []
    assert route_after_evaluate(result) == "escalate"


def test_escalation_names_the_sprint_and_handles_empty_contract():
    """Escalating on an empty contract must not claim 'max retries exceeded'."""
    empty = handle_escalation({"sprint_contract": [], "current_sprint": 2, "total_sprints": 3})
    assert empty["final_verdict"] == "FAIL"
    assert "empty contract" in empty["error"]
    assert "Sprint 2/3" in empty["error"]

    failed = handle_escalation({
        "sprint_contract": [{"id": "c1", "description": "x", "status": "FAIL", "evidence": "e"}],
        "current_sprint": 3,
        "total_sprints": 3,
    })
    assert "Sprint 3/3" in failed["error"]
    assert "Unresolved" in failed["error"]
