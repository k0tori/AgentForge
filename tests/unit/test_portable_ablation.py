"""Exercise batch setup, isolation, interrupted exports and offline remeasurement."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

import pytest

from scripts import run_ablation as batch
from scripts import run_live_smoke as launcher
from src.config import settings
from src.harness.ablation.fixture import copy_fixture

REPO = Path(__file__).resolve().parents[2] / "toy-repo"


@pytest.fixture
def args(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", False)
    monkeypatch.setattr(settings, "DEEPSEEK_API_KEY", "example-credential")
    return argparse.Namespace(
        profiles="full", runs=1, pre_tag=True, fixture=str(REPO), workdir=str(tmp_path / "work"),
        intent=batch.DEFAULT_INTENT, remeasure="", max_total_tokens=None, check_only=False, portable=True,
        out=str(tmp_path / "report" / "report.json"),
    )


def _measure(path):
    assert (Path(path) / "src/models/note.py").is_file()
    return {
        "suite": {"passed": 15, "failed": 0, "exit_code": 0, "failed_tests": []},
        "suite_passes": True, "lint": {"issue_count": 0, "exit_code": 0},
        "lint_clean": True, "mappers_ok": True, "many_to_many": False, "conventions_ok": None,
        "test_functions": 15,
    }


def _probe(path, *, relationships=True):
    exists = (Path(path) / "src/models/tag.py").is_file()
    count = 5 if relationships else 2
    return {
        "ok": exists, "expected": count, "passed": count if exists else 0,
        "failed": 0 if exists else count, "exit_code": 0 if exists else 1, "failed_tests": [],
    }


@pytest.mark.parametrize("bad_control", [False, True])
async def test_preflight_cannot_spend_a_key_even_when_configured(args, monkeypatch, bad_control):
    args.check_only = not bad_control
    monkeypatch.setattr(batch, "measure_baseline", _measure)
    probe = (lambda *a, **kw: _probe(REPO, **kw)) if bad_control else _probe
    monkeypatch.setattr(batch, "measure_tag_api", probe)
    monkeypatch.setattr(batch, "run_task", lambda **kw: pytest.fail("called the model workflow"))
    assert await batch._main(args) == (3 if bad_control else 0)
    report = json.loads(Path(args.out).read_text(encoding="utf-8"))
    assert report["controls"]["ok"] is not bad_control
    assert report["runs"] == [] and report["meta"]["check_only"]


async def test_export_survives_container_removal_and_detects_a_changed_zip(args, tmp_path, monkeypatch):
    monkeypatch.setattr(batch, "measure_baseline", _measure)
    monkeypatch.setattr(batch, "measure_codebase", _measure)
    monkeypatch.setattr(batch, "measure_tag_api", _probe)
    candidate = copy_fixture(REPO, tmp_path / "original")
    monkeypatch.setattr(batch, "checkout_result", lambda *a: candidate)

    async def synthetic(**kwargs):
        return {"result_branch": "fixture", "final_verdict": "PASS", "cost_breakdown": {"total": {"tokens": 75}}}

    monkeypatch.setattr(batch, "run_task", synthetic)
    assert await batch._main(args) == 0
    output = Path(args.out)
    report = json.loads(output.read_text(encoding="utf-8"))
    row, = report["runs"]
    assert row["codebase"] is None and row["archive"].startswith("candidates/full-1-")
    archive = output.parent / row["archive"]
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == row["sha256"]
    assert str(tmp_path) not in output.read_text(encoding="utf-8")
    monkeypatch.setattr(batch, "run_task", lambda **kw: pytest.fail("paid during replay"))
    monkeypatch.setattr(settings, "SANDBOX_MODE", "host")
    second = tmp_path / "review" / "rechecked.json"
    assert batch._remeasure(output, second) == 4
    assert not second.exists()
    monkeypatch.setattr(settings, "SANDBOX_MODE", "docker")
    assert batch._remeasure(output, second) == 0
    assert (second.parent / row["archive"]).read_bytes() == archive.read_bytes()
    archive.write_bytes(b"changed")
    assert batch._remeasure(output, tmp_path / "unverified.json") == 4
    assert not (tmp_path / "unverified.json").exists()


@pytest.mark.parametrize("name", ["../name.zip", "/name.zip", "nested/name.zip", "bad.txt"])
def test_archives_are_written_only_to_the_candidate_directory(tmp_path, name):
    source = tmp_path / "source"
    source.touch()
    with pytest.raises(ValueError, match="Invalid candidate"):
        batch._copy_candidate(source, tmp_path, name)


def test_invalid_batch_options_stop_before_building_or_spending(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "_docker", lambda *a, **k: pytest.fail("started Docker"))
    for options in ({"runs": 0}, {"profiles": ()}, {"profiles": ("bare", "bare")}, {"max_total_tokens": 0}):
        with pytest.raises(ValueError):
            launcher.run(check_only=False, experiment=launcher.Experiment(tmp_path / "unused", **options))
    with pytest.raises(ValueError, match="existing"):
        launcher.run(check_only=False, experiment=launcher.Experiment(tmp_path))
    monkeypatch.setattr(sys, "argv", ["script", "--runs", "2"])
    with pytest.raises(SystemExit):
        launcher.main()


def test_check_mode_passes_no_key_and_never_falls_back_to_paid_smoke(args, tmp_path, monkeypatch):
    experiment = launcher.Experiment(tmp_path / "check", runs=3, max_total_tokens=3000000)
    seen = []

    def run(*command, stdin="", **kwargs):
        seen.append(command)
        assert not stdin and settings.DEEPSEEK_API_KEY not in str(command)
        if command[0] == "cp":
            report = {"controls": {"ok": True}, "meta": {"check_only": True}, "runs": []}
            (experiment.output / "report.json").write_text(json.dumps(report), encoding="utf-8")
        return ""

    monkeypatch.setattr(launcher, "_docker", run)
    assert launcher.run(check_only=True, experiment=experiment) == 0
    batch_command, = [c for c in seen if launcher._BATCH in c]
    assert "check" in batch_command and "live" not in batch_command
    assert "--pre-tag" in batch_command and "--portable" in batch_command
    assert "3000000" in batch_command and all("pip" not in c for c in seen)
    assert seen[-1][-3:] == ("down", "--volumes", "--remove-orphans")


def test_live_batch_uses_stdin_and_exports_completed_results_even_after_interruption(args, tmp_path, monkeypatch):
    experiment = launcher.Experiment(tmp_path / "incomplete")
    monkeypatch.setattr(settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    commands = []

    def interrupted(*command, stdin="", **kwargs):
        commands.append(command)
        assert settings.DEEPSEEK_API_KEY not in str(command)
        if launcher._BATCH in command:
            assert json.loads(stdin) == settings.DEEPSEEK_API_KEY
            raise RuntimeError("budget exhausted")
        assert not stdin
        return ""

    monkeypatch.setattr(launcher, "_docker", interrupted)
    with pytest.raises(RuntimeError, match="budget exhausted"):
        launcher.run(check_only=False, experiment=experiment)
    assert commands[-3][0] == "cp" and commands[-2][0] == "rm" and "down" in commands[-1]


def test_completed_batch_rejects_missing_or_changed_results(tmp_path, monkeypatch):
    experiment = launcher.Experiment(tmp_path / "output", profiles=("full",))

    def export(*command, **kwargs):
        if command[0] == "cp":
            output = experiment.output
            (output / "candidates").mkdir()
            (output / "candidates/trial.zip").write_bytes(b"modified")
            doc = {
                "controls": {"ok": True}, "meta": {"complete": True},
                "runs": [{"profile": "full", "run_index": 1, "measure": {"measured": True},
                          "archive": "candidates/trial.zip", "sha256": "unexpected"}],
            }
            (output / "report.json").write_text(json.dumps(doc), encoding="utf-8")
        return ""

    monkeypatch.setattr(launcher, "_docker", export)
    with pytest.raises(RuntimeError, match="does not match"):
        launcher._run_experiment("test", experiment, check_only=False)
