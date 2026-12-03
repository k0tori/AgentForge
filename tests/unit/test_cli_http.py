"""The CLI is an HTTP client. It does not run a task inside this process."""
from __future__ import annotations

import inspect
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from src import cli


def test_cli_source_does_not_call_run_task():
    assert "run_task(" not in inspect.getsource(cli)


def test_python_module_entry_rejects_a_blank_key():
    root = Path(__file__).resolve().parents[2]
    ran = subprocess.run(
        [sys.executable, "-m", "src.cli", "add a helper", "--codebase", "toy-repo", "--api-key", ""],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert ran.returncode == 1
    assert "unauthorized" in ran.stdout
    body = json.loads(ran.stdout)
    assert body["status"] == "failed"


def test_cli_rejects_a_non_local_api_url(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["add a helper", "--codebase", "toy-repo", "--api-url", "http://example.com", "--api-key", "k"])
    assert exc.value.code == 1
    assert "api_unreachable" in capsys.readouterr().out


def test_cli_reports_unauthorized_without_pretending_success(monkeypatch, capsys, tmp_path: Path):
    repo = _repo(tmp_path / "repo")

    def fake_open(request, timeout=60):
        del request, timeout
        raise cli.urllib.error.HTTPError(
            url="http://127.0.0.1:8000/api/v1/codebases",
            code=401,
            msg="unauthorized",
            hdrs=None,
            fp=io.BytesIO(b'{"detail":"Invalid or missing API key"}'),
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "add a helper",
                "--codebase",
                str(repo),
                "--api-key",
                "wrong-key",
                "--change-path",
                "src/ping.py",
                "--change-content",
                "def ping() -> str:\n    return \"pong\"\n",
            ]
        )
    assert exc.value.code == 1
    body = json.loads(capsys.readouterr().out)
    assert body["status"] == "failed"
    assert body["error_code"] == "unauthorized"
    assert body["result_branch"] is None


def test_missing_api_is_not_a_local_task(monkeypatch, capsys, tmp_path: Path):
    repo = _repo(tmp_path / "repo")
    called = {"run": False}

    def boom(*_args, **_kwargs):
        called["run"] = True
        raise AssertionError("run_task")

    def unreachable(request, timeout=60):
        del request, timeout
        raise cli.urllib.error.URLError("refused")

    monkeypatch.setattr("src.workflow.graph.run_task", boom)
    monkeypatch.setattr(cli.urllib.request, "urlopen", unreachable)
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "add a helper",
                "--codebase",
                str(repo),
                "--api-key",
                "test-api-key",
                "--change-path",
                "src/ping.py",
                "--change-content",
                "def ping() -> str:\n    return \"pong\"\n",
            ]
        )
    assert exc.value.code == 1
    assert called["run"] is False
    body = json.loads(capsys.readouterr().out)
    assert body["status"] == "failed"
    assert body["error_code"] == "api_unreachable"


def test_compose_does_not_mount_a_home_directory():
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert "$HOME" not in compose
    assert "/home/" not in compose


def _repo(path: Path) -> Path:
    import subprocess

    path.mkdir()
    (path / "src").mkdir()
    (path / "src" / "keep.py").write_text("value = 1\n", encoding="utf-8")
    git = ["git", "-c", "user.email=test@local", "-c", "user.name=test", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    subprocess.run([*git, "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", "base"], cwd=path, check=True, capture_output=True)
    return path
