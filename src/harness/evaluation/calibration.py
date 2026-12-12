"""LLM-as-judge calibration (design doc section 5.6).

The Evaluator is an LLM judge, and a judge whose scores drift from human
ratings quietly corrupts every PASS/FAIL it reports. Calibration measures
that drift: a set of recorded diffs with human scores is re-scored by the
Evaluator and the average absolute difference is reported.

This module used to be a framework with zero callers — `CalibrationSuite`
existed, nothing loaded samples into it and nothing ran it. It is now wired
into the evaluation flow as an opt-in check: when
``CALIBRATION_SAMPLES_PATH`` points at a JSONL samples file, the Evaluator
re-scores the samples after each evaluation and records the drift report in
state (report-only, like the sprint verdict — it never drives routing).
Each calibration LLM call costs tokens, which is why it is off by default.

Sample file format (one JSON object per line)::

    {"code_diff": "...", "human_score": 82, "description": "clean CRUD add"}
    {"code_diff": "...", "human_score": 35, "description": "...",
     "criteria": [{"id": "c1", "description": "tests pass"}]}
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

#: Average absolute drift above this (on the 0-100 scale) means the judge
#: needs recalibration. Unchanged from the original hardcoded threshold.
DRIFT_ALERT_THRESHOLD = 15.0

#: An evaluator callable: (code_diff, contract) -> score dict or raw score.
EvaluatorFn = Callable[[str, list[dict]], Awaitable[dict | float]]


@dataclass
class CalibrationSample:
    """A known-quality code sample with human rating for calibration."""

    code_diff: str
    human_score: float  # 0-100
    description: str
    criteria: list[dict] | None = None

    def contract(self) -> list[dict]:
        """The contract to score this sample against, always starting FAIL.

        Samples may carry their own criteria; otherwise the description is
        the single criterion, judged Default-FAIL like every real contract.
        """
        if self.criteria:
            return [
                {
                    "id": str(c.get("id") or f"c{i + 1}"),
                    "description": str(c.get("description", "")),
                    "status": "FAIL",
                }
                for i, c in enumerate(self.criteria)
            ]
        return [{"id": "calibration", "description": self.description, "status": "FAIL"}]


def _coerce_score(result: dict | float | int) -> float:
    """Accept an evaluator result as a score dict or a bare number."""
    if isinstance(result, bool):
        raise TypeError("evaluator_fn returned a bool, expected a score")
    if isinstance(result, (int, float)):
        return float(result)
    if isinstance(result, dict):
        return float(result.get("score", 0) or 0)
    raise TypeError(
        f"evaluator_fn returned {type(result).__name__}, expected dict with 'score' or a number"
    )


def _parse_sample(raw: object, where: str) -> CalibrationSample:
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: expected a JSON object, got {type(raw).__name__}")
    code_diff = raw.get("code_diff")
    if not isinstance(code_diff, str) or not code_diff:
        raise ValueError(f"{where}: 'code_diff' must be a non-empty string")
    human_score = raw.get("human_score")
    if isinstance(human_score, bool) or not isinstance(human_score, (int, float)):
        raise ValueError(f"{where}: 'human_score' must be a number in [0, 100]")
    if not 0 <= float(human_score) <= 100:
        raise ValueError(f"{where}: 'human_score' {human_score} is outside [0, 100]")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ValueError(f"{where}: 'description' must be a string")
    criteria = raw.get("criteria")
    if criteria is not None:
        if not isinstance(criteria, list) or not all(isinstance(c, dict) for c in criteria):
            raise ValueError(f"{where}: 'criteria' must be a list of objects")
    return CalibrationSample(
        code_diff=code_diff,
        human_score=float(human_score),
        description=description,
        criteria=criteria,
    )


@dataclass
class CalibrationSuite:
    """Stores known-quality samples and reports the judge's drift on them."""

    samples: list[CalibrationSample] = field(default_factory=list)
    drift_threshold: float = DRIFT_ALERT_THRESHOLD

    def add_sample(self, sample: CalibrationSample) -> None:
        """Add a calibration sample."""
        self.samples.append(sample)

    def get_samples(self) -> list[CalibrationSample]:
        """Return a copy of the samples (callers must not mutate our list)."""
        return list(self.samples)

    @classmethod
    def from_jsonl(cls, path: str | Path, *, drift_threshold: float = DRIFT_ALERT_THRESHOLD) -> CalibrationSuite:
        """Load samples from a JSONL file (one object per line).

        Raises ValueError naming the offending line — a calibration file
        that silently loads half its samples would report a drift computed
        over the wrong set.
        """
        sample_path = Path(path)
        suite = cls(drift_threshold=drift_threshold)
        for lineno, line in enumerate(
            sample_path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if not line.strip():
                continue
            where = f"{sample_path}:{lineno}"
            try:
                raw = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{where}: invalid JSON: {exc}") from exc
            suite.samples.append(_parse_sample(raw, where))
        return suite

    async def run_calibration(self, evaluator_fn: EvaluatorFn) -> dict:
        """Run evaluator against all calibration samples and compare to human ratings.

        Args:
            evaluator_fn: Async callable ``(code_diff, contract)`` returning
                a dict with a ``score`` key (0-100) or a bare number.

        Returns:
            Calibration report with per-sample and aggregate statistics.
        """
        results = []
        for sample in self.samples:
            eval_result = await evaluator_fn(sample.code_diff, sample.contract())
            score = _coerce_score(eval_result)
            drift = abs(score - sample.human_score)
            results.append(
                {
                    "description": sample.description,
                    "human_score": sample.human_score,
                    "evaluator_score": score,
                    "drift": drift,
                }
            )

        avg_drift = sum(r["drift"] for r in results) / len(results) if results else 0
        return {
            "samples": results,
            "n_samples": len(results),
            "average_drift": avg_drift,
            "drift_threshold": self.drift_threshold,
            "needs_recalibration": avg_drift > self.drift_threshold,
        }
