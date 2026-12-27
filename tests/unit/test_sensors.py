"""Computational sensor gate."""
from __future__ import annotations

from unittest.mock import AsyncMock, Mock

from langchain_core.messages import AIMessage

from src.agents.evaluator import EvaluatorAgent, assess_sensors


def test_clean_sensors_pass():
    ok, detail = assess_sensors({
        "tests": {"passed": 3, "failed": 0, "exit_code": 0, "output": ""},
        "lint": {"issues": [], "exit_code": 0, "issue_count": 0},
    })
    assert ok is True
    assert detail == ""


def test_zero_counts_with_nonzero_exit_fail():
    """Collection errors report 0 passed and 0 failed. The exit code still fails the gate."""
    ok, detail = assess_sensors({
        "tests": {"passed": 0, "failed": 0, "exit_code": 2, "output": "error: file not found"},
        "lint": {"issues": [], "exit_code": 0, "issue_count": 0},
    })
    assert ok is False
    assert "exit=2" in detail


def test_sensor_exception_fails():
    ok, detail = assess_sensors({"error": "No such file or directory: 'python'"})
    assert ok is False
    assert "python" in detail


def test_all_skipped_is_not_a_passing_measurement():
    ok, detail = assess_sensors({
        "tests": {"passed": 0, "failed": 0, "exit_code": 0, "output": "17 skipped"},
        "lint": {"exit_code": 0},
    })
    assert not ok
    assert "passed=0" in detail


async def test_omitted_judgement_cannot_reuse_a_pass_from_before_a_retry(tmp_path, monkeypatch):
    llm = Mock()
    llm.chat = AsyncMock(return_value=AIMessage(content='{"criteria_results": []}'))
    agent = EvaluatorAgent(llm)
    monkeypatch.setattr(agent, "_run_sensors", AsyncMock(return_value={
        "tests": {"passed": 3, "failed": 0, "exit_code": 0}, "lint": {"exit_code": 0}
    }))
    state = {
        "codebase_path": str(tmp_path), "sprint_workspace": str(tmp_path),
        "sprint_contract": [{"id": "rule", "description": "must hold", "status": "PASS", "evidence": "old"}],
    }
    result = await agent.execute(state)
    assert result["sprint_contract"][0]["status"] == "FAIL"
    assert result["sprint_contract"][0]["evidence"] == ""
    assert result["retry_count"] == 1
    assert state["sprint_contract"][0]["status"] == "PASS"
