"""The Docker wrapper must never pass a model key to the sandbox or Compose."""
from __future__ import annotations

import subprocess

import pytest

from scripts import run_live_smoke as smoke

FAKE = "in-memory-test-credential"


@pytest.fixture
def calls(monkeypatch):
    recorded = []
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_API_KEY", FAKE)
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("DEEPSEEK_API_KEY", FAKE)
    monkeypatch.setenv("GITHUB_TOKEN", "test-github-token")

    def capture(cmd, **kwargs):
        assert FAKE not in str(cmd)
        assert kwargs["env"]["DEEPSEEK_API_KEY"] == ""
        assert "GITHUB_TOKEN" not in kwargs["env"]
        assert kwargs["env"]["COMPOSE_DISABLE_ENV_FILE"] == "1"
        recorded.append((cmd, kwargs["input"]))
        return subprocess.CompletedProcess(cmd, 0, "REAL_PLANNER_VERIFIED\nREAL_PGE_VERIFIED " + FAKE)

    monkeypatch.setattr(smoke.subprocess, "run", capture)
    return recorded


def test_key_only_reaches_trusted_test_process(calls, capsys):
    assert smoke.run(check_only=False) == 0
    paid = [(cmd, data) for cmd, data in calls if data]
    assert len(paid) == 1
    cmd, data = paid[0]
    assert cmd[1:3] == ["exec", "-i"] and cmd[-1] == "live" and FAKE in data
    assert FAKE not in capsys.readouterr().out
    project = calls[0][0][3]
    assert project.startswith("afsmoke")
    assert calls[-2][0] == ["docker", "rm", "-f", f"{project}-check"]
    assert calls[-1][0][3] == project
    assert calls[-1][0][-3:] == ["down", "--volumes", "--remove-orphans"]


def test_check_only_keeps_existing_key_out_of_every_command(calls):
    assert smoke.run(check_only=True) == 0
    assert all(not data for _, data in calls)
    assert any(cmd[-1] == "check" for cmd, _ in calls)


def test_unconfigured_or_redirected_model_does_not_start_docker(calls, monkeypatch):
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_BASE_URL", "https://other.invalid")
    assert smoke.run(check_only=False) == 2
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_API_KEY", " ")
    assert smoke.run(check_only=False) == 2
    assert not calls


def test_missing_cache_does_not_silently_mount_a_parent_directory(calls, tmp_path):
    assert smoke.run(check_only=True, model_cache=tmp_path) == 2
    assert not calls


def test_retrieval_preflight_fails_before_key_delivery(calls, tmp_path):
    (tmp_path / smoke._MODEL_DIR / "snapshots").mkdir(parents=True)
    with pytest.raises(RuntimeError, match="No local retrieval evidence"):
        smoke.run(check_only=False, model_cache=tmp_path)
    assert all(not data for _, data in calls)
    assert any(cmd[-1].endswith("prepare_retrieval.py") for cmd, _ in calls)
    assert calls[-2][0][1] == "rm" and "down" in calls[-1][0]


@pytest.mark.parametrize("output", [
    "3 skipped", "REAL_PGE_ESCALATED", "REAL_PGE_VERIFIED", "REAL_PLANNER_VERIFIED", "",
])
def test_no_positive_evidence_does_not_pass(monkeypatch, output):
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_API_KEY", FAKE)
    monkeypatch.setattr(smoke.settings, "DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setattr(smoke, "_docker", lambda *a, **kw: output)
    assert smoke.run(check_only=False) == 1


def test_teardown_on_test_failure(calls, monkeypatch):
    runner = smoke.subprocess.run

    def fail(cmd, **kwargs):
        if cmd[-1] == "live":
            return subprocess.CompletedProcess(cmd, 2, FAKE)
        return runner(cmd, **kwargs)

    monkeypatch.setattr(smoke.subprocess, "run", fail)
    with pytest.raises(RuntimeError) as error:
        smoke.run(check_only=False)
    assert FAKE not in str(error.value)
    assert calls[-2][0][1] == "rm" and "down" in calls[-1][0]
