"""Price cache reads separately and keep rejected calls free of sensitive log data."""
from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from src.agents.planner import PlannerAgent
from src.config import settings
from src.harness.observability.cost import CostTracker
from src.llm.client import LLMClient
from src.llm.errors import ModelCallError

# Monday in Beijing. 01:00 UTC is the start of the first peak window.
QUIET = datetime(2026, 12, 28, 0, 30, tzinfo=UTC)
PEAK = datetime(2026, 12, 28, 1, 0, tzinfo=UTC)


def test_reasoning_effort_is_explicitly_opt_in(monkeypatch):
    monkeypatch.setattr(settings, "DEEPSEEK_REASONING_EFFORT", "")
    assert "reasoning_effort" not in LLMClient()._model._default_params
    monkeypatch.setattr(settings, "DEEPSEEK_REASONING_EFFORT", "low")
    assert LLMClient()._model._default_params["reasoning_effort"] == "low"


def test_cache_is_a_subset_of_input_and_each_call_keeps_its_price_window():
    tracker = CostTracker(model="deepseek-flash")
    tracker.record("generator", 1000000, 50000, cache_read_tokens=800000, at=QUIET)
    tracker.record("planner", 1000000, 50000, cache_read_tokens=800000, at=PEAK)
    report = tracker.get_breakdown()
    assert report["generator"]["estimated_cost_cny"] == pytest.approx(0.416)
    assert report["planner"]["estimated_cost_cny"] == pytest.approx(0.832)
    assert report["total"] == {
        "calls": 2, "peak_calls": 1, "input_tokens": 2000000, "cache_read_tokens": 1600000,
        "output_tokens": 100000, "tokens": 2100000, "estimated_cost_cny": 1.248,
    }
    tracker.reset()
    assert tracker.get_breakdown()["total"]["tokens"] == 0


@pytest.mark.parametrize(("hour", "peak"), [(0, False), (1, True), (4, False), (6, True), (10, False)])
def test_beijing_time_windows_and_weekends(hour, peak):
    tracker = CostTracker(model="deepseek-v4-pro")
    tracker.record("chat", 1000000, 1000000, at=PEAK.replace(hour=hour))
    tracker.record("chat", 1000000, 0, cache_read_tokens=2000000, at=PEAK.replace(day=27, hour=hour))
    total = tracker.get_breakdown()["total"]
    assert total["peak_calls"] == int(peak)
    assert total["estimated_cost_cny"] == pytest.approx((36 if peak else 18) + 0.15)


def test_unknown_model_reports_tokens_without_a_guessed_price():
    tracker = CostTracker(model="unpriced")
    tracker.record("generator", 10, 2)
    assert tracker.get_breakdown()["total"]["tokens"] == 12
    assert tracker.get_breakdown()["total"]["estimated_cost_cny"] is None


def test_raw_provider_usage_fallback_and_flash_alias():
    tracker = CostTracker(model="deepseek-v4-flash")
    tracker.record_response("planner", {}, {
        "prompt_tokens": 110, "completion_tokens": 22, "prompt_cache_hit_tokens": 60,
    })
    total = tracker.get_breakdown()["total"]
    assert total["tokens"] == 132 and total["cache_read_tokens"] == 60 and total["estimated_cost_cny"] > 0


async def test_task_budget_is_shared_by_roles_but_not_by_tasks():
    model = AsyncMock()
    model.chat.return_value = AIMessage(content="ok", usage_metadata={
        "input_tokens": 20, "output_tokens": 10, "total_tokens": 30,
    })
    agent = PlannerAgent(model)
    tracker = CostTracker(token_budget=50)
    for role in ("planner", "generator"):
        await agent.record_cost([], {"cost_tracker": tracker}, role)
    with pytest.raises(ModelCallError) as exc:
        await agent.record_cost([], {"cost_tracker": tracker}, "evaluator")
    assert exc.value.code == "model_budget_exhausted"
    assert model.chat.await_count == 2
    total = tracker.get_breakdown()["total"]
    assert (total["tokens"], total["budget_tokens"], total["remaining_tokens"]) == (60, 50, 0)
    other = CostTracker(token_budget=50)
    await agent.record_cost([], {"cost_tracker": other}, "planner")
    assert other.get_breakdown()["total"]["remaining_tokens"] == 20


async def test_missing_usage_stops_only_budgeted_runs_and_is_never_priced_at_zero():
    model = AsyncMock()
    model.chat.return_value = AIMessage(content="ok")
    agent = PlannerAgent(model)
    tracker = CostTracker(token_budget=100)
    for _ in range(2):
        with pytest.raises(ModelCallError) as exc:
            await agent.record_cost([], {"cost_tracker": tracker}, "planner")
        assert exc.value.code == "model_usage_missing"
    assert model.chat.await_count == 1
    assert tracker.get_breakdown()["total"]["usage_incomplete"]
    tracker.reset()
    tracker.require_budget()
    free = CostTracker(token_budget=0)
    await agent.record_cost([], {"cost_tracker": free}, "planner")
    assert free.get_breakdown()["total"]["estimated_cost_cny"] is None


@pytest.mark.parametrize("use_details", [True, False])
async def test_agent_records_provider_cache_reads(use_details):
    usage = {"input_tokens": 106, "output_tokens": 38, "total_tokens": 144}
    if use_details:
        usage["input_token_details"] = {"cache_read": 87}
    reply = AIMessage(
        content="ok", usage_metadata=usage,
        response_metadata={"token_usage": {"prompt_cache_hit_tokens": 60}},
    )
    model = AsyncMock()
    model.chat.return_value = reply
    tracker = CostTracker()
    await PlannerAgent(model).record_cost([], {"cost_tracker": tracker}, "planner")
    usage = tracker.get_breakdown()["total"]
    assert usage["cache_read_tokens"] == (87 if use_details else 60)
    assert usage["tokens"] == 144


@pytest.mark.parametrize(("status", "attempts"), [(400, 1), (401, 1), (402, 1), (429, 3), (503, 3)])
async def test_retry_only_transient_provider_errors_without_echoing_the_body(status, attempts, caplog):
    error = RuntimeError("a-private-provider-diagnostic")
    error.status_code = status
    rejected = AsyncMock(side_effect=error)
    client = LLMClient()
    client._base_delay = 0
    with pytest.raises(RuntimeError):
        await client._retry_with_backoff(rejected)
    assert rejected.await_count == attempts
    assert "a-private-provider-diagnostic" not in caplog.text
