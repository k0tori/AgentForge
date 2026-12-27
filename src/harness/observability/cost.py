"""Per-role token counters and estimates for the configured DeepSeek model."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from src.config import settings
from src.llm.errors import MESSAGES, ModelCallError

# CNY per million tokens (cached input, uncached input, output), off-peak.
# https://api-docs.deepseek.com/zh-cn/quick_start/pricing/ (2026-12-28)
_OFF_PEAK_RATES = {
    "deepseek-flash": (0.02, 1.0, 4.0),
    "deepseek-v4-pro": (0.15, 4.5, 13.5),
}
for _alias in ("deepseek-v4-flash", "deepseek-v4-flash-vision-exp"):
    _OFF_PEAK_RATES[_alias] = _OFF_PEAK_RATES["deepseek-flash"]
_BEIJING = timezone(timedelta(hours=8))


def _peak_period(at: datetime) -> bool:
    """Weekday peak estimate. A public holiday can still be billed off-peak."""
    local = at.astimezone(_BEIJING)
    return local.weekday() < 5 and (9 <= local.hour < 12 or 14 <= local.hour < 18)


@dataclass
class _Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    calls: int = 0
    peak_calls: int = 0
    cost_cny: float = 0.0

    def as_dict(self, priced: bool) -> dict:
        return {
            "tokens": self.input_tokens + self.output_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "calls": self.calls,
            "peak_calls": self.peak_calls,
            "estimated_cost_cny": round(self.cost_cny, 8) if priced else None,
        }


@dataclass
class CostTracker:
    """Account for every completed response in its own time window."""

    model: str = field(default_factory=lambda: settings.DEEPSEEK_MODEL)
    token_budget: int = field(default_factory=lambda: settings.TASK_TOKEN_BUDGET)
    _usage: dict[str, _Usage] = field(default_factory=dict, init=False)
    _total: _Usage = field(default_factory=_Usage, init=False)
    _incomplete: bool = field(default=False, init=False)

    def require_budget(self) -> None:
        """Check completed calls only. An in-flight response can cross the limit."""
        if self.token_budget and self._incomplete:
            raise ModelCallError("model_usage_missing", MESSAGES["model_usage_missing"])
        if self.token_budget and self._total.input_tokens + self._total.output_tokens >= self.token_budget:
            raise ModelCallError("model_budget_exhausted", MESSAGES["model_budget_exhausted"])

    def record_response(self, role: str, usage: dict, provider: dict) -> None:
        inputs = usage.get("input_tokens", provider.get("prompt_tokens"))
        outputs = usage.get("output_tokens", provider.get("completion_tokens"))
        if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0 or inputs + outputs == 0:
            self._incomplete = True
            self.require_budget()
            return
        details = usage.get("input_token_details") or {}
        cached = details.get("cache_read", provider.get("prompt_cache_hit_tokens", 0))
        self.record(role, inputs, outputs, cache_read_tokens=cached if type(cached) is int else 0)

    def record(
        self, role: str, input_tokens: int = 0, output_tokens: int = 0, *,
        cache_read_tokens: int = 0, at: datetime | None = None,
    ) -> None:
        # The input count already includes cached tokens.
        cached = max(0, min(input_tokens, cache_read_tokens))
        peak = _peak_period(at or datetime.now(_BEIJING))
        rates = _OFF_PEAK_RATES.get(self.model)
        cost = 0.0
        if rates:
            hit, miss, output = rates
            base = cached * hit + (input_tokens - cached) * miss + output_tokens * output
            cost = base * (2 if peak else 1) / 1_000_000
        for usage in (self._usage.setdefault(role, _Usage()), self._total):
            usage.calls += 1
            usage.peak_calls += int(peak)
            usage.input_tokens += input_tokens
            usage.output_tokens += output_tokens
            usage.cache_read_tokens += cached
            usage.cost_cny += cost

    def get_breakdown(self) -> dict:
        priced = self.model in _OFF_PEAK_RATES
        breakdown = {role: usage.as_dict(priced) for role, usage in self._usage.items()}
        breakdown["total"] = self._total.as_dict(priced and not self._incomplete)
        if self._incomplete:
            breakdown["total"]["usage_incomplete"] = True
        if self.token_budget:
            total = breakdown["total"]
            total["budget_tokens"] = self.token_budget
            total["remaining_tokens"] = max(0, self.token_budget - total["tokens"])
        return breakdown

    def reset(self) -> None:
        self._usage.clear()
        self._total = _Usage()
        self._incomplete = False
