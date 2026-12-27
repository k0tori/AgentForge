"""Validate the experiment against a real published ref without a model call."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pytest

from scripts import run_ablation
from src.config import settings
from src.harness.ablation import measure
from src.harness.ablation.fixture import copy_fixture
from src.harness.workspace import SprintWorkspace


def test_pre_tag_fixture_keeps_guide_and_untouched_source(tmp_path):
    source = Path(__file__).resolve().parents[2] / "toy-repo"
    original = (source / "src/main.py").read_bytes()
    fixture = copy_fixture(source, tmp_path / "before", pre_tag=True)
    assert not list(fixture.glob("src/*/tag.py"))
    assert not (fixture / "tests/test_tag.py").exists()
    assert "tag_router" not in (fixture / "src/main.py").read_text(encoding="utf-8")
    assert (fixture / "CONVENTIONS.md").read_bytes() == (source / "CONVENTIONS.md").read_bytes()
    assert (fixture / "src/models/note.py").is_file()
    assert (source / "src/main.py").read_bytes() == original
    assert (source / "src/models/tag.py").is_file()


async def test_measurement_follows_the_result_ref_and_never_erases_a_previous_run(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "test_base.py").write_text("def test_base():\n    assert True\n")
    experiments = tmp_path / "runs"
    existing = experiments / "full-1"
    existing.mkdir(parents=True)
    (existing / "keep").touch()

    async def publish(codebase_path, task_id, **kwargs):
        workspace = SprintWorkspace(codebase_path, task_id, 1)
        try:
            root = Path(workspace.create())
            (root / "test_result.py").write_text("def test_result():\n    assert False\n")
            return {"result_branch": workspace.publish(), "final_verdict": "PASS"}
        finally:
            workspace.discard()

    monkeypatch.setattr(run_ablation, "run_task", publish)
    report = await run_ablation._run_one("full", 1, fixture, experiments, "fixture", 1)
    assert report["measure"]["measured"] is True
    assert report["measure"]["tests_added"] == 1
    assert report["measure"]["suite_passes"] is False
    assert report["measure"]["suite"]["failed"] == 1
    assert (Path(report["codebase"]) / "test_result.py").is_file()
    assert (existing / "keep").exists()
    assert not (fixture / ".git").exists()
    assert not (fixture / "test_result.py").exists()


async def test_missing_artifact_does_not_score_baseline_as_a_pass(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "base.py").write_text("value = 1\n")

    async def missing(**kwargs):
        return {"error_code": "missing_model_config", "final_verdict": "FAIL"}

    monkeypatch.setattr(run_ablation, "run_task", missing)
    monkeypatch.setattr(run_ablation, "measure_codebase", lambda _: pytest.fail("measured source"))
    report = await run_ablation._run_one("full", 1, fixture, tmp_path / "runs", "fixture", 0)
    assert report["codebase"] is None
    assert report["measure"]["measured"] is False
    assert report["measure"]["suite"]["exit_code"] is None
    assert run_ablation._aggregate([report])["measured"] == 0
    assert run_ablation._aggregate([report])["task_satisfied"] == 0
    assert run_ablation._aggregate([report])["avg_cost_cny"] is None


@pytest.mark.parametrize("missing", [
    {"measured": False}, {"suite_passes": False}, {"many_to_many": False}, {"mappers_ok": None},
    {"lint_clean": False}, {"conventions_ok": None}, {"tests_added": 0}, {"tag_api": None},
    {"tag_api": {"ok": False}},
])
def test_tag_scenario_requires_all_independent_checks(missing):
    complete = {
        "measured": True, "suite_passes": True, "many_to_many": True, "mappers_ok": True,
        "lint_clean": True, "conventions_ok": True, "tests_added": 1, "tag_api": {"ok": True},
    }
    assert run_ablation._satisfied(complete)
    assert not run_ablation._satisfied(complete | missing)


def test_only_real_test_declarations_count(tmp_path):
    (tmp_path / "test_sample.py").write_text(
        '"""def test_in_docstring(): pass"""\n'
        "def helper():\n    def test_nested(): pass\n"
        "async def test_async(): pass\n"
        "class TestCase:\n    def test_method(self): pass\n"
        "class Example:\n    def test_helper(self): pass\n"
    )
    (tmp_path / "util_test.py").write_text("def test_top_level(): pass\n")
    (tmp_path / "test_broken.py").write_text("def test_broken(:")
    (tmp_path / "utils.py").write_text("def test_other(): pass\n")
    assert measure.count_test_functions(tmp_path) == 3


def test_write_counts_cover_all_sprints_and_exclude_rejected_calls():
    state = {
        "writes_completed": 0,
        "structured_trace": {"timeline": [
            {"tool_calls": [{"tool": "write_file", "result": "Written 12 bytes to a.py"}]},
            {"tool_calls": [{"tool": "write_file", "result": "Written 20 bytes to b.py"},
                            {"tool": "write_file", "result": "BLOCKED: denied"}]},
            {"tool_calls": [{"tool": "write_file", "result": "Error: disk"},
                            {"tool": "read_file", "result": "Written 12 bytes to a.py"}]},
        ]},
    }
    assert run_ablation._successful_writes(state) == 2


async def test_residual_branch_is_not_an_accepted_result(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "base.py").touch()

    async def late(**kwargs):
        return {"result_branch": "late", "residual_branch": "late", "error_code": "execution_timeout"}

    monkeypatch.setattr(run_ablation, "run_task", late)
    report = await run_ablation._run_one("full", 1, fixture, tmp_path / "runs", run_ablation.TAG_SCENARIO, 0)
    assert not report["measure"]["measured"] and report["measure"]["tag_api"] is None
    assert report["outcome"]["result_branch"] == "late"


async def test_partial_results_survive_a_stopped_experiment(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    (fixture / "base.py").touch()
    args = argparse.Namespace(
        fixture=str(fixture), workdir=str(tmp_path / "work"), profiles="bare,full", runs=2,
        out=str(tmp_path / "report.json"), intent=run_ablation.TAG_SCENARIO, remeasure="", pre_tag=False,
        max_total_tokens=None, check_only=False, portable=False,
    )
    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", False)
    monkeypatch.setattr(run_ablation, "has_model_credential", lambda: True)
    monkeypatch.setattr(run_ablation, "measure_baseline", lambda _: {
        "suite_passes": True, "suite": {"passed": 1, "failed": 0, "exit_code": 0},
        "many_to_many": False, "test_functions": 1,
    })
    calls = []

    async def fail(ablation, **kwargs):
        if calls:
            previous = json.loads(Path(args.out).read_text(encoding="utf-8"))
            assert len(previous["runs"]) == len(calls)
            assert previous["meta"]["complete"] is False
        calls.append(ablation)
        return {"error_code": "model_insufficient_balance" if len(calls) == 3 else "publish_rejected"}

    monkeypatch.setattr(run_ablation, "run_task", fail)
    assert await run_ablation._main(args) == 2
    assert calls == ["bare", "full", "full"]
    report = json.loads(Path(args.out).read_text(encoding="utf-8"))
    assert report["meta"]["complete"] is False
    assert report["summary"]["full"]["measured"] == 0
    assert report["summary"]["bare"]["avg_cost_cny"] is None
    assert "中间结果" in Path(args.out).with_suffix(".md").read_text(encoding="utf-8")
    assert run_ablation._remeasure(Path(args.out), tmp_path / "offline.json") == 0
    assert calls == ["bare", "full", "full"]

    calls.clear()
    args.out = str(tmp_path / "limited.json")
    args.max_total_tokens = 100
    args.intent = "Do not persist this test-credential-value"
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "test-credential-value")

    async def budgeted(max_total_tokens, **kwargs):
        calls.append(max_total_tokens)
        return {"error_code": "publish_rejected", "cost_breakdown": {"total": {"tokens": 60}}}

    monkeypatch.setattr(run_ablation, "run_task", budgeted)
    assert await run_ablation._main(args) == 2
    assert calls == [100, 40]
    output = Path(args.out).read_text(encoding="utf-8")
    assert "test-credential-value" not in output
    assert "test-credential-value" not in Path(args.out).with_suffix(".md").read_text(encoding="utf-8")
    assert json.loads(output)["meta"]["stop_reason"] == "experiment_budget_exhausted"


def test_probes_reject_missing_features_without_changing_the_toy_repo(tmp_path):
    source = Path(__file__).resolve().parents[2] / "toy-repo"
    fixture = copy_fixture(source, tmp_path / "before", pre_tag=True)
    control = measure.measure_tag_api(str(fixture), relationships=False)
    assert not control["ok"] and control["failed"] == 2
    crud = measure.measure_tag_api(str(source), relationships=False)
    assert crud["ok"] and crud["passed"] == 2, crud
    links = measure.measure_tag_api(str(source))
    assert not links["ok"] and links["failed"] == 3 and links["passed"] == 2, links
    assert not list(source.glob("checks_*")) and not list(fixture.glob("checks_*"))


def test_fixture_cannot_copy_into_itself_or_reuse_an_existing_destination(tmp_path):
    fixture = tmp_path / "fixture"
    fixture.mkdir()
    with pytest.raises(ValueError):
        copy_fixture(fixture, fixture / "another")
    target = tmp_path / "experiment"
    target.mkdir()
    with pytest.raises(FileExistsError):
        copy_fixture(fixture, target)


def test_docker_measurement_never_imports_the_candidate_on_the_host(tmp_path, monkeypatch):
    fixture = tmp_path / "fixture"
    (fixture / "src" / "models").mkdir(parents=True)
    (fixture / "src" / "models" / "__init__.py").touch()
    attempts = tmp_path / "attempts"
    attempts.mkdir()
    monkeypatch.setattr(settings, "SANDBOX_MODE", "docker")
    monkeypatch.setattr(settings, "SANDBOX_WORKSPACE_ROOT", str(attempts))
    names = iter(["a" * 32, "b" * 32])
    monkeypatch.setattr("src.harness.sandbox.client.prepare", lambda: next(names))
    seen = []

    def sensor(path, *, test_file=None, allowed_workspace):
        assert Path(path).parent == attempts
        assert path == allowed_workspace
        if test_file:
            assert "configure_mappers()" in (Path(path) / test_file).read_text()
        seen.append(test_file)
        return {"passed": 1, "failed": 0, "failed_tests": [], "exit_code": 0}

    monkeypatch.setattr(measure, "run_tests", sensor)
    monkeypatch.setattr(measure, "run_lint", lambda *a, **k: {"issue_count": 0, "exit_code": 1})
    result = measure.measure_codebase(str(fixture))
    assert result["mappers_ok"] and result["suite_passes"]
    assert not result["lint_clean"]
    assert len(seen) == 2 and seen[0] is None and seen[1].startswith("test_mappers_")
    assert all(not list(path.iterdir()) for path in attempts.iterdir())
