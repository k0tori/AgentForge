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
from src.result_branch import export_bundle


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


def test_a_failed_run_does_not_import_its_branch(monkeypatch, capsys, tmp_path: Path):
    repo = _repo(tmp_path / "repo")
    source = _repo(tmp_path / "source")
    task_id = "11111111-1111-1111-1111-111111111111"
    branch = f"agentforge/{task_id}"
    _commit_branch(source, branch, "src/kept.py", "def kept() -> str:\n    return \"held\"\n")
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    seen: list[str] = []

    def fake_open(request, timeout=60):
        del timeout
        seen.append(request.full_url)
        if request.full_url.endswith("/bundle"):
            raise AssertionError("a normal run must not fetch a failed bundle")
        if request.full_url.endswith("/codebases"):
            return _Response(201, b'{"codebase_path": "/app/.agentforge/intake/abc"}')
        if request.full_url.endswith("/tasks/"):
            body = json.dumps({"task_id": task_id, "status": "pending"}).encode()
            return _Response(202, body)
        return _Response(200, _task_body(task_id, "failed", branch, error="rejected and not an accepted result"))

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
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
    body = json.loads(capsys.readouterr().out)
    assert body["status"] == "failed"
    assert body["error"] == "rejected and not an accepted result"
    assert body["result_branch"] == branch
    assert not any(url.endswith("/bundle") for url in seen)
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
    assert _agentforge_refs(repo) == ""
    assert not (repo / "src" / "kept.py").exists()


def test_import_task_keeps_failed_and_interrupted_status(monkeypatch, capsys, tmp_path: Path):
    task_id = "22222222-2222-2222-2222-222222222222"
    branch = f"agentforge/{task_id}"
    source = _repo(tmp_path / "source")
    tip = _commit_branch(source, branch, "src/kept.py", "def kept() -> str:\n    return \"held\"\n")
    payload = export_bundle(source, branch)
    error = "Process restarted while this task was in progress. It did not succeed. Branch is not an accepted result."
    cases = (
        ("interrupted", error, None, "not_run", None),
        ("failed", "Publish rejected and is not an accepted result.", "publish_rejected", "failed", "FAIL"),
    )
    current: dict[str, str | None] = {}

    def fake_open(request, timeout=60):
        del timeout
        if request.full_url.endswith("/bundle"):
            return _Response(200, payload)
        return _Response(
            200,
            _task_body(
                task_id,
                str(current["status"]),
                branch,
                error=str(current["error"]),
                error_code=current["error_code"],
                acceptance=current["acceptance"],
                final_verdict=current["final_verdict"],
            ),
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    for status, message, code, acceptance, verdict in cases:
        current.update(
            {
                "status": status,
                "error": message,
                "error_code": code,
                "acceptance": acceptance,
                "final_verdict": verdict,
            }
        )
        repo = _repo(tmp_path / f"repo-{status}")
        bare = tmp_path / f"{status}.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True, capture_output=True)
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        with pytest.raises(SystemExit) as exc:
            cli.main(
                [
                    "--import-task",
                    task_id,
                    "--codebase",
                    str(repo),
                    "--push",
                    "--api-key",
                    "test-api-key",
                ]
            )
        assert exc.value.code == 1
        body = json.loads(capsys.readouterr().out)
        assert body["status"] == status
        assert body["error"] == message
        assert body["error_code"] == code
        assert body["acceptance"] == acceptance
        assert body["final_verdict"] == verdict
        assert body["demo_completed"] is False
        assert body["result_branch"] == branch
        assert subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip() == tip
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD"],
            text=True,
        ).strip() == "refs/heads/main"
        assert subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"], text=True) == ""
        assert not (repo / "src" / "kept.py").exists()
        shown = subprocess.check_output(["git", "-C", str(repo), "show", f"{branch}:src/kept.py"], text=True)
        assert 'return "held"' in shown
        remote = subprocess.run(
            ["git", "ls-remote", str(bare), f"refs/heads/{branch}"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert remote.returncode == 0
        assert remote.stdout.strip() == ""


def test_import_task_without_a_recorded_branch_writes_nothing(monkeypatch, capsys, tmp_path: Path):
    repo = _repo(tmp_path / "repo")
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

    def fake_open(request, timeout=60):
        del request, timeout
        return _Response(
            200,
            _task_body("33333333-3333-3333-3333-333333333333", "interrupted", None, error="no branch was recorded"),
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(
            [
                "--import-task",
                "33333333-3333-3333-3333-333333333333",
                "--codebase",
                str(repo),
                "--push",
                "--api-key",
                "test-api-key",
            ]
        )
    assert exc.value.code == 1
    body = json.loads(capsys.readouterr().out)
    assert body["status"] == "failed"
    assert body["error_code"] == "result_branch_missing"
    assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
    assert _agentforge_refs(repo) == ""


def test_compose_does_not_mount_a_home_directory():
    compose = Path("docker-compose.yml").read_text(encoding="utf-8")
    assert "$HOME" not in compose
    assert "/home/" not in compose


TASK = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def test_detach_query_and_resume_without_a_second_submission(monkeypatch, tmp_path):
    calls = []
    states = iter(["running", "running", "completed"])

    def fake_open(request, timeout):
        calls.append(request.get_method())
        if request.full_url.endswith("/codebases"):
            return _Response(201, b'{"codebase_path": "/app/intake"}')
        if request.full_url.endswith("/tasks/"):
            return _Response(202, json.dumps({"task_id": TASK, "status": "pending"}).encode())
        assert request.full_url.endswith("/tasks/" + TASK)
        return _Response(200, _task_body(TASK, next(states), f"agentforge/{TASK}", error=None))

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(cli, "_sleep", lambda: None)
    repo = _repo(tmp_path / "repo")
    submitted = cli.execute(["change", "--executor", "pge", "--codebase", str(repo), "--no-wait"])
    assert submitted["task_id"] == TASK
    assert calls == ["POST", "POST"]
    assert cli.execute(["--get-task", TASK])["status"] == "running"
    assert cli.execute(["--wait-task", TASK])["status"] == "completed"
    assert calls == ["POST", "POST", "GET", "GET", "GET"]
    assert _agentforge_refs(repo) == ""


def test_retry_detaches_using_the_new_task_id(monkeypatch):
    def fake_open(request, timeout):
        assert request.full_url.endswith(f"/tasks/{TASK}/retry")
        return _Response(202, json.dumps({"task_id": OTHER, "status": "pending"}).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    assert cli.execute(["--retry-task", TASK, "--no-wait"])["task_id"] == OTHER


def test_wait_timeout_preserves_task_id_and_resume_command(monkeypatch):
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(cli.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(cli, "_sleep", lambda: None)
    monkeypatch.setattr(cli, "_get_task", lambda *args: {"status": "running"})
    with pytest.raises(cli.CliError) as exc:
        cli.execute(["--wait-task", TASK, "--wait-timeout", "1"])
    assert exc.value.summary["task_id"] == TASK
    assert exc.value.summary["error_code"] == "api_timeout"
    assert f"--wait-task {TASK}" in exc.value.summary["error"]


@pytest.mark.parametrize("failure_count", [0, 1, 2])
def test_batch_delete_exit_code_and_per_task_failures(monkeypatch, capsys, failure_count):
    ids = [TASK, OTHER]

    def fake_open(request, timeout):
        assert request.get_method() == "POST"
        assert request.full_url.endswith("/tasks/batch-delete")
        assert json.loads(request.data) == {"task_ids": [TASK, OTHER, TASK]}
        failed = [
            {"task_id": tid, "error_code": "not_terminal", "detail": "sk-hidden123"}
            for tid in ids[:failure_count]
        ]
        return _Response(200, json.dumps({"total": 2, "deleted": ids[failure_count:], "failed": failed}).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--batch-delete", TASK, OTHER, TASK])
    assert exc.value.code == int(bool(failure_count))
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == ("deleted", "partial", "failed")[failure_count]
    assert result["deleted"] == ids[failure_count:]
    assert [row["task_id"] for row in result["failed"]] == ids[:failure_count]
    assert "sk-hidden" not in str(result)


@pytest.mark.parametrize("args", [
    ["--get-task", TASK, "--delete-task", OTHER],
    ["--batch-delete", "bad-id"],
    ["--batch-delete", *([TASK] * 101)],
    ["--no-wait", "--push"],
    ["--no-wait", "--get-task", TASK],
    ["--wait-task", TASK, "--wait-timeout", "0"],
    ["change", "--delete-task", TASK],
])
def test_invalid_or_ambiguous_actions_do_not_send_requests(monkeypatch, args):
    monkeypatch.setattr(cli.urllib.request, "urlopen", lambda *a, **k: pytest.fail("unexpected HTTP call"))
    with pytest.raises((SystemExit, cli.CliError)):
        cli.execute(args)


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> bool:
        return False


def _task_body(
    task_id: str,
    status: str,
    branch: str | None,
    *,
    error: str,
    error_code: str | None = None,
    acceptance: str | None = None,
    final_verdict: str | None = None,
) -> bytes:
    return json.dumps(
        {
            "task_id": task_id,
            "status": status,
            "error": error,
            "error_code": error_code,
            "result": {
                "final_verdict": final_verdict,
                "acceptance": acceptance,
                "demo_completed": False,
                "result_branch": branch,
                "code_diff": "",
                "degradations": [],
            },
        }
    ).encode()


def _commit_branch(repo: Path, branch: str, relative: str, content: str) -> str:
    git = ["git", "-C", str(repo), "-c", "user.email=test@local", "-c", "user.name=test", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", branch], check=True, capture_output=True)
    target = repo / relative
    target.write_text(content, encoding="utf-8")
    subprocess.run([*git, "add", "--", relative], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", "result"], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


def _agentforge_refs(repo: Path) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "for-each-ref", "refs/heads/agentforge"],
        text=True,
    ).strip()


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
