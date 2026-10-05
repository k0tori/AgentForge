"""Tests for the structured execution trace (design doc 6.1, 批次 3.1).

`TraceCollector` existed since the beginning and nothing ever constructed one
(缺陷 5).  It is now wired into the graph, and these tests cover the wiring
rather than the dataclass:

* one step per node, attributed to the right agent and sprint;
* a ``generate`` step carries **only that attempt's** tool calls — the raw
  ``execution_trace`` is cumulative across the whole run, and a step that
  re-listed every earlier call would be useless for replay;
* the evaluator step carries the verdict and the weighted score, which is why
  those two fields had to be added to ``TraceStep`` (批次 3.2);
* the trace never reaches the Evaluator (硬约束 1).
"""

from __future__ import annotations

import pytest

from src.harness.evaluation.fresh_context import EvalInput, FreshContextEvaluator
from src.harness.observability.cost import CostTracker
from src.harness.observability.trace import TraceCollector
from src.workflow.graph import _append_trace_step, _build_trace_summary, _traced


def _state(collector: TraceCollector, **overrides) -> dict:
    base = {
        "task_id": "task-1",
        "current_sprint": 1,
        "execution_trace": [],
        "final_verdict": None,
        "dimension_scores": {},
        "cost_tracker": None,
        "trace_collector": collector,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# One step per node
# ---------------------------------------------------------------------------


def test_plan_step_is_attributed_to_the_planner():
    collector = TraceCollector()
    before = _state(collector)
    after = _state(collector, plan=[{"id": 1, "description": "models"}])

    _append_trace_step(before, "plan", after, duration_ms=250)

    step = collector.timeline[0]
    assert (step.agent, step.action, step.sprint) == ("planner", "plan", 1)
    assert step.duration_ms == 250
    assert step.tool_calls == []


def test_generate_step_captures_only_this_attempts_calls():
    """The raw trace is cumulative; a step must describe one attempt."""
    collector = TraceCollector()
    earlier = {"tool_name": "read_file", "args": {"path": "a.py"}, "result": "old"}
    before = _state(collector, execution_trace=[earlier])
    after = _state(
        collector,
        execution_trace=[
            earlier,
            {"tool_name": "write_file", "args": {"path": "b.py"}, "result": "ok"},
        ],
    )

    _append_trace_step(before, "generate", after, duration_ms=900)

    step = collector.timeline[0]
    assert [call.tool for call in step.tool_calls] == ["write_file"]
    assert step.tool_calls[0].args == {"path": "b.py"}
    assert (step.agent, step.action) == ("generator", "generate")


def test_evaluate_step_records_verdict_and_weighted_score():
    collector = TraceCollector()
    after = _state(
        collector,
        final_verdict="PASS",
        dimension_scores={
            "functional_correctness": 100,
            "code_quality": 100,
            "security": 100,
            "architecture_fit": 100,
            "test_coverage": 100,
        },
    )

    _append_trace_step(_state(collector), "evaluate", after, duration_ms=12)

    step = collector.timeline[0]
    assert (step.agent, step.action) == ("evaluator", "evaluate")
    assert step.verdict == "PASS"
    assert step.score == pytest.approx(100.0)


def test_evaluate_step_score_reflects_the_weights():
    """The score is the weighted sum, not the plain mean."""
    collector = TraceCollector()
    after = _state(
        collector,
        final_verdict="FAIL",
        dimension_scores={"functional_correctness": 0, "test_coverage": 100},
    )

    _append_trace_step(_state(collector), "evaluate", after, duration_ms=1)

    # functional_correctness weighs 0.30, test_coverage 0.15 → 15.0, not 50.
    assert collector.timeline[0].score == pytest.approx(15.0)


async def test_traced_wrapper_records_the_token_delta_for_its_role():
    """Per-step token usage must be sampled *around* the node, not read twice.

    ``before`` and ``after`` share one ``CostTracker`` instance — state carries
    it by reference — so reading it from both states gives a delta of exactly
    zero.  The first version of this wiring did that, and every step reported 0
    tokens; this test is what caught it.
    """
    tracker = CostTracker()
    collector = TraceCollector()
    state = _state(collector, cost_tracker=tracker)

    async def node(current):
        current["cost_tracker"].record("generator", input_tokens=10, output_tokens=5)
        return current

    await _traced("generate", node)(state)

    assert collector.timeline[0].tokens_used == 15


def test_tokens_used_can_be_supplied_directly():
    collector = TraceCollector()
    _append_trace_step(
        _state(collector), "generate", _state(collector), duration_ms=1, tokens_used=42
    )

    assert collector.timeline[0].tokens_used == 42


def test_missing_collector_is_not_an_error():
    """A run driven without a collector must still work."""
    _append_trace_step({}, "plan", {}, duration_ms=1)


def test_to_dict_carries_verdict_and_score():
    collector = TraceCollector()
    collector.start_trace("task-1")
    collector.add_step(agent="evaluator", action="evaluate", sprint=2, verdict="PASS", score=87.5)

    document = collector.to_dict()

    step = document["timeline"][0]
    assert step["verdict"] == "PASS"
    assert step["score"] == 87.5
    assert step["sprint"] == 2


def test_zero_score_is_emitted_rather_than_dropped():
    """0.0 is falsy — a naive `if score` would silently lose a real value."""
    collector = TraceCollector()
    collector.add_step(agent="evaluator", action="evaluate", verdict="FAIL", score=0.0)

    assert collector.to_dict()["timeline"][0]["score"] == 0.0


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def test_summary_counts_retries_from_the_trace():
    """Retries are derived, not counted separately: an extra evaluate step *is* a retry."""
    collector = TraceCollector()
    collector.add_step(agent="planner", action="plan", sprint=1)
    collector.add_step(agent="evaluator", action="evaluate", sprint=1)
    collector.add_step(agent="evaluator", action="evaluate", sprint=1)
    collector.add_step(agent="evaluator", action="evaluate", sprint=2)

    summary = _build_trace_summary(
        collector, {"final_verdict": "PASS", "total_sprints": 2}, duration_ms=1000, total_tokens=500
    )

    assert summary.total_steps == 4
    assert summary.sprint_retries == 1
    assert summary.sprints_completed == 2
    assert summary.total_duration_ms == 1000
    assert summary.total_tokens == 500
    assert summary.final_verdict == "PASS"


def test_summary_reports_partial_progress_on_failure():
    collector = TraceCollector()
    summary = _build_trace_summary(
        collector,
        {"final_verdict": "FAIL", "current_sprint": 3, "total_sprints": 4},
        duration_ms=1,
        total_tokens=0,
    )

    assert summary.sprints_completed == 2


def test_summary_does_not_count_sprints_as_complete_when_the_run_errored():
    """A PASS verdict plus an error is still a failed run."""
    collector = TraceCollector()
    summary = _build_trace_summary(
        collector,
        {"final_verdict": "PASS", "current_sprint": 2, "total_sprints": 4, "error": "boom"},
        duration_ms=1,
        total_tokens=0,
    )

    assert summary.sprints_completed == 1


# ---------------------------------------------------------------------------
# Fresh-context isolation (硬约束 1)
# ---------------------------------------------------------------------------


def test_the_trace_cannot_reach_the_evaluator():
    """The structured trace is the raw trace in another shape — both stay hidden."""
    full_state = {
        "code_diff": "diff",
        "sprint_contract": [],
        "execution_trace": [{"tool_name": "read_file"}],
        "trace_collector": TraceCollector(),
        "structured_trace": {"timeline": []},
    }

    eval_input = FreshContextEvaluator.build_eval_input("diff", [])

    assert set(EvalInput.__dataclass_fields__) == {"code_diff", "sprint_contract"}
    assert FreshContextEvaluator.validate_no_leakage(eval_input, full_state) is True
