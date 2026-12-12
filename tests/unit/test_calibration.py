"""Tests for LLM-as-judge calibration wiring (design doc section 5.6).

`CalibrationSuite` used to be a framework with zero callers: nothing loaded
samples, nothing adapted the Evaluator to its `evaluator_fn` shape, and the
README listed it as ready-but-not-enabled. These tests pin the whole path:

    JSONL samples -> CalibrationSuite -> EvaluatorAgent scoring adapter
    (weighted rubric score, fresh-context only) -> drift report in state

and the opt-in property: with no samples path configured, evaluation makes
exactly one LLM call and reports `calibration_report is None`.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import src.agents.evaluator as evaluator_module
from src.agents.evaluator import EvaluatorAgent
from src.config import settings
from src.harness.evaluation.calibration import CalibrationSuite

PAYLOAD = {
    "criteria_results": [{"id": "c1", "status": "PASS", "evidence": "looks fine"}],
    "dimension_scores": {
        "functional_correctness": 90,
        "code_quality": 90,
        "security": 90,
        "architecture_fit": 90,
        "test_coverage": 90,
    },
    "blocking_issues": [],
    "feedback": "",
}


class _FakeLLM:
    """Duck-typed LLMClient: records prompts, returns a fixed JSON payload."""

    def __init__(self, payload: dict) -> None:
        self.payload = payload
        self.calls = 0
        self.prompts: list[str] = []

    def build_messages(self, system_prompt: str, user_content: str):
        self.prompts.append(system_prompt + "\n" + user_content)
        return [SystemMessage(content=system_prompt), HumanMessage(content=user_content)]

    async def chat(self, messages, tools=None, tool_choice=None):
        self.calls += 1
        return AIMessage(content=json.dumps(self.payload))


def _write_samples(path: Path, rows: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )
    return path


# ---------------------------------------------------------------------------
# JSONL loading
# ---------------------------------------------------------------------------


def test_from_jsonl_loads_samples_with_and_without_criteria(tmp_path: Path):
    path = _write_samples(
        tmp_path / "samples.jsonl",
        [
            {"code_diff": "diff-a", "human_score": 82, "description": "clean"},
            {
                "code_diff": "diff-b",
                "human_score": 35,
                "description": "noisy",
                "criteria": [{"description": "tests pass"}],
            },
        ],
    )
    suite = CalibrationSuite.from_jsonl(path)
    samples = suite.get_samples()
    assert [s.human_score for s in samples] == [82.0, 35.0]
    # No criteria recorded: the description becomes the single dummy criterion.
    assert samples[0].contract() == [
        {"id": "calibration", "description": "clean", "status": "FAIL"}
    ]
    # Recorded criteria keep their meaning but always start FAIL.
    assert samples[1].contract() == [
        {"id": "c1", "description": "tests pass", "status": "FAIL"}
    ]


@pytest.mark.parametrize(
    "line, match",
    [
        ("not json", "invalid JSON"),
        (json.dumps({"human_score": 10}), "code_diff"),
        (json.dumps({"code_diff": "d", "human_score": 150}), "outside"),
        (json.dumps({"code_diff": "d", "human_score": "high"}), "human_score"),
        (json.dumps({"code_diff": "d", "human_score": True}), "human_score"),
    ],
)
def test_from_jsonl_rejects_malformed_lines_with_line_numbers(tmp_path: Path, line, match):
    path = tmp_path / "bad.jsonl"
    path.write_text(line + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=match) as err:
        CalibrationSuite.from_jsonl(path)
    assert ":1:" in str(err.value)


def test_from_jsonl_missing_file_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        CalibrationSuite.from_jsonl(tmp_path / "nope.jsonl")


# ---------------------------------------------------------------------------
# Drift computation
# ---------------------------------------------------------------------------


async def test_run_calibration_computes_average_drift():
    rows = CalibrationSuite()
    from src.harness.evaluation.calibration import CalibrationSample

    rows.add_sample(CalibrationSample(code_diff="a", human_score=90, description="a"))
    rows.add_sample(CalibrationSample(code_diff="b", human_score=50, description="b"))

    async def fake_evaluator(code_diff, contract):
        return {"score": 80}

    report = await rows.run_calibration(fake_evaluator)
    assert report["n_samples"] == 2
    assert report["average_drift"] == pytest.approx((10 + 30) / 2)
    assert report["needs_recalibration"] is True
    assert report["drift_threshold"] == 15.0
    assert [r["drift"] for r in report["samples"]] == [10.0, 30.0]


async def test_run_calibration_accepts_bare_number_scores():
    from src.harness.evaluation.calibration import CalibrationSample

    suite = CalibrationSuite()
    suite.add_sample(CalibrationSample(code_diff="a", human_score=80, description="a"))

    async def fake_evaluator(code_diff, contract):
        return 80.0

    report = await suite.run_calibration(fake_evaluator)
    assert report["samples"][0]["evaluator_score"] == 80.0
    assert report["average_drift"] == 0.0
    assert report["needs_recalibration"] is False


# ---------------------------------------------------------------------------
# Evaluator adapter
# ---------------------------------------------------------------------------


async def test_score_diff_returns_weighted_rubric_score():
    agent = EvaluatorAgent(_FakeLLM(PAYLOAD))  # type: ignore[arg-type]
    result = await agent.score_diff(
        "some diff", [{"id": "c1", "description": "x", "status": "FAIL"}]
    )
    assert result["score"] == pytest.approx(90.0)
    assert result["dimension_scores"]["security"] == 90


async def test_score_diff_never_sees_execution_trace():
    """Fresh-context isolation applies to calibration scoring too: the
    trace sentinel in state must not appear in the prompt."""
    llm = _FakeLLM(PAYLOAD)
    agent = EvaluatorAgent(llm)  # type: ignore[arg-type]
    state = {"execution_trace": [{"result": "TRACE-SENTINEL-12345"}]}
    await agent.score_diff("diff", [{"id": "c1", "description": "x"}], state=state)  # type: ignore[arg-type]
    assert llm.calls == 1
    assert "TRACE-SENTINEL-12345" not in "\n".join(llm.prompts)


async def test_run_calibration_check_end_to_end_with_fake_llm(tmp_path: Path):
    samples = _write_samples(
        tmp_path / "samples.jsonl",
        [
            {"code_diff": "diff-a", "human_score": 90, "description": "a"},
            {"code_diff": "diff-b", "human_score": 40, "description": "b"},
        ],
    )
    llm = _FakeLLM(PAYLOAD)  # scores everything 90
    agent = EvaluatorAgent(llm)  # type: ignore[arg-type]
    report = await agent.run_calibration_check(samples_path=str(samples))
    assert llm.calls == 2
    assert report["n_samples"] == 2
    assert report["average_drift"] == pytest.approx((0 + 50) / 2)
    assert report["needs_recalibration"] is True


# ---------------------------------------------------------------------------
# execute() hook: opt-in, report-only
# ---------------------------------------------------------------------------


def _evaluator_state(tmp_path: Path) -> dict:
    return {
        "code_diff": "some diff",
        "sprint_contract": [{"id": "c1", "description": "works", "status": "FAIL"}],
        "sprint_workspace": str(tmp_path),
        "codebase_path": str(tmp_path),
        "task_id": "calibration-test",
    }


async def test_execute_without_calibration_path_skips_check(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "CALIBRATION_SAMPLES_PATH", "")
    llm = _FakeLLM(PAYLOAD)
    agent = EvaluatorAgent(llm)  # type: ignore[arg-type]
    with (
        patch.object(evaluator_module, "run_tests", return_value={"passed": 1, "failed": 0, "exit_code": 0}),
        patch.object(evaluator_module, "run_lint", return_value={"issue_count": 0, "exit_code": 0}),
    ):
        result = await agent.execute(_evaluator_state(tmp_path))
    assert result["calibration_report"] is None
    assert llm.calls == 1  # only the evaluation itself


async def test_execute_with_calibration_path_records_report(tmp_path: Path, monkeypatch):
    samples = _write_samples(
        tmp_path / "samples.jsonl",
        [{"code_diff": "diff-a", "human_score": 90, "description": "a"}],
    )
    monkeypatch.setattr(settings, "CALIBRATION_SAMPLES_PATH", str(samples))
    llm = _FakeLLM(PAYLOAD)
    agent = EvaluatorAgent(llm)  # type: ignore[arg-type]
    with (
        patch.object(evaluator_module, "run_tests", return_value={"passed": 1, "failed": 0, "exit_code": 0}),
        patch.object(evaluator_module, "run_lint", return_value={"issue_count": 0, "exit_code": 0}),
    ):
        result = await agent.execute(_evaluator_state(tmp_path))
    report = result["calibration_report"]
    assert report is not None
    assert report["n_samples"] == 1
    assert report["average_drift"] == pytest.approx(0.0)
    assert llm.calls == 2  # evaluation + one calibration sample


async def test_execute_calibration_failure_does_not_fail_evaluation(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(
        settings, "CALIBRATION_SAMPLES_PATH", str(tmp_path / "missing.jsonl")
    )
    llm = _FakeLLM(PAYLOAD)
    agent = EvaluatorAgent(llm)  # type: ignore[arg-type]
    with (
        patch.object(evaluator_module, "run_tests", return_value={"passed": 1, "failed": 0, "exit_code": 0}),
        patch.object(evaluator_module, "run_lint", return_value={"issue_count": 0, "exit_code": 0}),
    ):
        result = await agent.execute(_evaluator_state(tmp_path))
    assert result["error"] is None
    assert "error" in result["calibration_report"]
    assert llm.calls == 1
