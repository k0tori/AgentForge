"""Validate the experiment against a real published ref without a model call."""
from __future__ import annotations

from pathlib import Path

import pytest

from scripts import run_ablation
from src.config import settings
from src.harness.ablation import measure
from src.harness.ablation.fixture import copy_fixture
from src.harness.workspace import SprintWorkspace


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
