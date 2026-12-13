from __future__ import annotations

import pytest

from src.workflow.state import Criterion, Step, validate_agent_state, validate_or_raise


def test_criterion_default_is_fail():
    """Every new criterion must start as FAIL."""
    c = Criterion(id="c1", description="test criterion")
    assert c.status == "FAIL"
    assert c.evidence == ""


def test_step_creation():
    """Test Step model creation."""
    s = Step(id=1, description="Create Tag model", dependencies=[])
    assert s.id == 1
    assert s.dependencies == []


def test_step_with_dependencies():
    """Test Step with dependencies."""
    s = Step(id=2, description="Create CRUD", dependencies=[1])
    assert s.dependencies == [1]


def test_criterion_can_be_pass():
    """Test that criterion status can be set to PASS."""
    c = Criterion(id="c1", description="test", status="PASS", evidence="tests passed")
    assert c.status == "PASS"
    assert c.evidence == "tests passed"


def test_validate_agent_state_accepts_partial_and_full_states():
    """Absent keys are fine (total=False, nodes return partial updates)."""
    assert validate_agent_state({}) == []
    valid = {
        "request": "add a tag",
        "current_sprint": 1,
        "total_sprints": 2,
        "retry_count": 0,
        "replan_count": 0,
        "writes_completed": 3,
        "generator_stuck": False,
        "sensors_passed": True,
        "error": None,
        "plan": [
            {
                "id": 1,
                "description": "sprint one",
                "criteria": [{"id": "c1", "description": "d", "sprint_id": 1, "status": "FAIL"}],
            }
        ],
        "sprint_contract": [{"id": "c1", "description": "d", "sprint_id": 2, "status": "PASS"}],
        "execution_trace": [],
        "dimension_scores": {"quality": 1.0},
    }
    assert validate_agent_state(valid) == []
    validate_or_raise(valid)


def test_validate_agent_state_catches_contract_status_violations():
    errors = validate_agent_state({"sprint_contract": [{"id": "c1", "status": "PASSED"}]})
    assert any("status" in error for error in errors)
    nested = validate_agent_state(
        {"plan": [{"id": 1, "criteria": [{"id": "c1", "status": "MAYBE"}]}]}
    )
    assert any("plan[0].criteria[0]" in error for error in nested)
    with pytest.raises(ValueError, match="Invalid AgentState"):
        validate_or_raise({"sprint_contract": [{"status": "MAYBE"}]})


def test_validate_agent_state_catches_sprint_pointer_and_counter_violations():
    assert validate_agent_state({"current_sprint": 0}) != []
    assert validate_agent_state({"current_sprint": 3, "total_sprints": 2}) != []
    assert validate_agent_state({"retry_count": -1}) != []
    assert validate_agent_state({"replan_count": -2}) != []
    # bool is an int subclass; a boolean counter is a type bug, not a count.
    assert validate_agent_state({"retry_count": True}) != []
    assert validate_agent_state({"current_sprint": "1"}) != []


def test_validate_agent_state_catches_wrong_field_types():
    assert validate_agent_state({"task_id": 123}) != []
    assert validate_agent_state({"generator_stuck": "yes"}) != []
    assert validate_agent_state({"sprint_contract": {"id": "c1"}}) != []
    assert validate_agent_state({"dimension_scores": [1, 2]}) != []
    assert validate_agent_state({"plan": [{"id": 0, "criteria": []}]}) != []
    errors = validate_agent_state(None)  # type: ignore[arg-type]
    assert errors and "mapping" in errors[0]
