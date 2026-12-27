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
