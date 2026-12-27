"""Documented full-stack boot: `docker compose up -d --build` with no service name.

This is not a config-file assertion. It fails when Docker or Compose is missing.
It does not use --no-deps and does not omit the API or the databases.
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.stack, pytest.mark.integration]

ROOT = Path(__file__).resolve().parents[2]
KEY = "agentforge-local-dev-key"
API_PORT = int(os.getenv("AGENTFORGE_API_PORT") or "8000")
BASE_URL = f"http://127.0.0.1:{API_PORT}"
DOCUMENTED = ("docker", "compose", "up", "-d", "--build")


def _require_compose() -> None:
    info = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=20, check=False)
    if info.returncode != 0:
        pytest.fail(f"Docker is not available; the documented stack was not started.\n{info.stderr}")
    version = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True, timeout=20, check=False)
    if version.returncode != 0:
        pytest.fail(f"Docker Compose is not available; the documented stack was not started.\n{version.stderr}")


def _env(demo: bool) -> dict[str, str]:
    env = os.environ.copy()
    # Removing the variable lets Compose reload it from a developer's .env.
    env["DEEPSEEK_API_KEY"] = ""
    env["HF_HUB_OFFLINE"] = "1"
    env["EMBEDDING_MODEL"] = "all-MiniLM-L6-v2"
    env["EMBEDDING_DIM"] = "384"
    env["EMBEDDING_USE_SYMBOLS"] = "false"
    env["RETRIEVAL_TIMEOUT_SECONDS"] = "20"
    env["COMPOSE_DISABLE_ENV_FILE"] = "1"
    env["ENABLE_PERSISTENCE"] = "true"
    for setting in ("PERSISTENCE_RETENTION_DAYS", "RESULT_BUNDLE_RETENTION_DAYS",
                    "RESULT_BUNDLE_MAX_TOTAL_BYTES", "RESULT_BUNDLE_MAX_FILE_BYTES"):
        env[setting] = "0"
    env.pop("DETERMINISTIC_EXECUTOR", None)
    env.pop("API_KEY", None)
    if demo:
        env["DETERMINISTIC_EXECUTOR"] = "1"
    return env


def _compose(project: str, *args: str, env: dict[str, str], timeout: int = 180) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        cwd=ROOT,
        env=env,
    )


def _http(method: str, path: str, body: dict | None = None, key: str | None = KEY) -> tuple[int, str]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-API-Key"] = key
    request = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()


def test_documented_compose_up_serves_demo_and_keeps_tasks():
    """Run the documented command, then the explicit demo override, both without a service name."""
    _require_compose()
    project = f"m5stack{uuid.uuid4().hex[:6]}"
    started = time.monotonic()
    demo_env = _env(True)
    plain_env = _env(False)
    persisted_host: Path | None = None
    try:
        argv = ["docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"), "up", "-d", "--build"]
        assert "--no-deps" not in argv
        assert argv[-3:] == ["up", "-d", "--build"]
        print("COMMAND", " ".join(DOCUMENTED), "project", project)
        up = subprocess.run(
            argv, capture_output=True, text=True, timeout=1800, check=False, cwd=ROOT, env=plain_env,
        )
        print("UP_EXIT", up.returncode)
        print(up.stdout[-2000:])
        print(up.stderr[-2000:])
        assert up.returncode == 0, up.stderr[-3000:]
        print("UP_SECONDS", round(time.monotonic() - started, 1))

        sandbox = _compose(project, "ps", "-aq", "sandbox", env=plain_env, timeout=30)
        executor = _compose(project, "ps", "-aq", "executor", env=plain_env, timeout=30)
        api = _compose(project, "ps", "-aq", "api", env=plain_env, timeout=30)
        postgres = _compose(project, "ps", "-aq", "postgres", env=plain_env, timeout=30)
        redis = _compose(project, "ps", "-aq", "redis", env=plain_env, timeout=30)
        assert all(item.stdout.strip() for item in (sandbox, executor, api, postgres, redis))
        sandbox_id = sandbox.stdout.strip()
        inspect = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}} {{.State.ExitCode}}", sandbox_id],
            capture_output=True, text=True, timeout=20, check=False,
        )
        print("SANDBOX", inspect.stdout.strip())
        assert inspect.stdout.strip() == "exited 0"

        deadline = time.monotonic() + 180
        health: dict = {}
        while time.monotonic() < deadline:
            try:
                status, raw = _http("GET", "/api/v1/health", key=None)
            except (urllib.error.URLError, ConnectionError, TimeoutError, OSError):
                time.sleep(2)
                continue
            if status == 200:
                health = json.loads(raw)
                print("HEALTH", raw)
                if health.get("postgres") is True and health.get("redis") is True:
                    break
            time.sleep(2)
        else:
            pytest.fail(f"API health did not report postgres and redis: {health}")
        assert health["status"] == "healthy"
        assert health["postgres"] is True
        assert health["redis"] is True
        assert KEY not in json.dumps(health)
        configured = _compose(
            project, "exec", "-T", "api", "python", "-c",
            "import os; print(os.environ.get('API_KEY') == 'agentforge-local-dev-key')",
            env=plain_env, timeout=30,
        )
        assert configured.stdout.strip() == "True", configured.stderr

        identity = _compose(project, "exec", "-T", "api", "id", "-u", env=plain_env, timeout=30)
        assert identity.stdout.strip() == "10002"
        api_mounts = subprocess.run(
            ["docker", "inspect", "-f", "{{json .Mounts}}", api.stdout.strip()],
            capture_output=True, text=True, timeout=20, check=False,
        )
        assert "docker.sock" not in api_mounts.stdout
        exec_mounts = subprocess.run(
            ["docker", "inspect", "-f", "{{json .Mounts}}", executor.stdout.strip()],
            capture_output=True, text=True, timeout=20, check=False,
        )
        assert "docker.sock" in exec_mounts.stdout

        # Keep the offline PGE path distinct from the deterministic demo
        # and the separately gated real-model smoke.
        probe = subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"),
             "exec", "-T", "api", "python", "-"],
            input=Path(__file__).with_name("compose_pge.py").read_text(encoding="utf-8"),
            capture_output=True, text=True, timeout=300, check=False, cwd=ROOT, env=plain_env,
        )
        assert probe.returncode == 0, probe.stderr[-2000:] + probe.stdout[-3000:]
        assert "SCRIPTED_PGE_VERIFIED" in probe.stdout
        print(next(line for line in probe.stdout.splitlines() if line.startswith("SCRIPTED_PGE_VERIFIED")))

        denied = _http(
            "POST",
            "/api/v1/tasks/",
            {"intent": "Add a tag without a key", "codebase": {"type": "local_path", "path": "/app/toy-repo"}},
            key=None,
        )
        assert denied[0] == 401

        created_status, created_raw = _http(
            "POST",
            "/api/v1/tasks/",
            {"intent": "Add a tag without a key", "codebase": {"type": "local_path", "path": "/app/toy-repo"}},
        )
        assert created_status == 202, created_raw
        failed_id = json.loads(created_raw)["task_id"]
        failed = _wait_task(failed_id)
        print("PGE", json.dumps(failed))
        assert failed["status"] == "failed"
        assert failed["error_code"] == "missing_model_config"
        stream = _read_sse(f"/api/v1/tasks/{failed_id}/stream")
        print("SSE", stream[:500])
        assert "missing_model_config" in stream
        assert "task_complete" in stream

        again = subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"), "up", "-d", "--build"],
            capture_output=True, text=True, timeout=1800, check=False, cwd=ROOT, env=demo_env,
        )
        assert again.returncode == 0, again.stderr[-2000:]
        assert "--no-deps" not in again.args
        _wait_health()
        prepare = _compose(
            project, "exec", "-T", "-u", "10002", "api", "bash", "-c",
            "rm -rf /app/.agentforge/work/toy-copy && "
            "cp -a /app/toy-repo /app/.agentforge/work/toy-copy && "
            "git -C /app/.agentforge/work/toy-copy init -b main && "
            "git -C /app/.agentforge/work/toy-copy -c user.email=you@example.com -c user.name=You add -A && "
            "git -C /app/.agentforge/work/toy-copy -c user.email=you@example.com -c user.name=You "
            "commit -m 'demo baseline'",
            env=demo_env,
            timeout=120,
        )
        assert prepare.returncode == 0, prepare.stderr[-2000:]
        before = _compose(
            project, "exec", "-T", "-u", "10002", "api",
            "git", "-C", "/app/.agentforge/work/toy-copy", "rev-parse", "HEAD",
            env=demo_env, timeout=30,
        )
        head_before = before.stdout.strip()

        demo_status, demo_raw = _http(
            "POST",
            "/api/v1/tasks/",
            {
                "intent": "Add a ping helper without a model",
                "codebase": {"type": "local_path", "path": "/app/.agentforge/work/toy-copy"},
                "options": {
                    "executor": "deterministic",
                    "idempotency_key": "ping-once",
                    "change": {"path": "src/ping.py", "content": "def ping() -> str:\n    return \"pong\"\n"},
                },
            },
        )
        assert demo_status == 202, demo_raw
        demo_id = json.loads(demo_raw)["task_id"]
        demo = _wait_task(demo_id)
        print("DEMO", json.dumps({k: demo.get(k) for k in ("status", "error_code", "result")}))
        assert demo["status"] == "completed"
        result = demo["result"]
        assert result["demo_completed"] is True
        assert result["acceptance"] == "not_run"
        assert result["final_verdict"] is None
        assert "def ping" in result["code_diff"]
        branch = result["result_branch"]
        assert branch.startswith("agentforge/")
        shown = _compose(
            project, "exec", "-T", "-u", "10002", "api",
            "git", "-C", "/app/.agentforge/work/toy-copy", "show", f"{branch}:src/ping.py",
            env=demo_env, timeout=30,
        )
        assert shown.returncode == 0, shown.stderr
        assert "return \"pong\"" in shown.stdout
        worktree = _compose(
            project, "exec", "-T", "-u", "10002", "api",
            "bash", "-c", "test ! -e /app/.agentforge/work/toy-copy/src/ping.py",
            env=demo_env, timeout=30,
        )
        assert worktree.returncode == 0
        head_after = _compose(
            project, "exec", "-T", "-u", "10002", "api",
            "git", "-C", "/app/.agentforge/work/toy-copy", "rev-parse", "HEAD",
            env=demo_env, timeout=30,
        )
        assert head_after.stdout.strip() == head_before

        # The in-container demo writes .agentforge/work, which is not an intake
        # token, so no result bundle is stored for it. This CLI task is the path
        # that writes one. Its intake copy is gone before the API is recreated.
        persisted = _submit_cli_result(demo_env)
        persisted_host = Path(persisted["host"])
        _assert_stored_bundle(project, demo_env, persisted["task_id"])
        intake_before = _compose(
            project, "exec", "-T", "api",
            "find", "/app/.agentforge/intake", "-mindepth", "1", "-maxdepth", "1",
            env=demo_env, timeout=30,
        )
        assert intake_before.returncode == 0, intake_before.stderr
        assert intake_before.stdout.strip() == ""
        before_bundle = _fetch_bundle(persisted["task_id"])
        assert _bundle_refs(before_bundle) == {f"refs/heads/{persisted['branch']}": persisted["tip"]}

        # Stop the API so this one-off can own the task database. It records a
        # branch, then a second owner marks that task interrupted and stores the
        # bundle before the intake copy disappears. The long-running API stays
        # stopped until that file is on the task volume.
        residual = _record_noncompleted_bundles(project, demo_env)
        residual_bundles: dict[str, bytes] = {}
        residual_tasks: dict[str, dict] = {}
        for kind, info in residual.items():
            denied = _http_bytes(f"/api/v1/tasks/{info['task_id']}/bundle", key=None)
            assert denied[0] == 401, denied[1][:200]
            residual_bundles[kind] = _fetch_bundle(info["task_id"])
            assert _bundle_refs(residual_bundles[kind]) == {f"refs/heads/{info['branch']}": info["tip"]}
            _assert_stored_bundle(project, demo_env, info["task_id"])
            task_status, task_raw = _http("GET", f"/api/v1/tasks/{info['task_id']}")
            assert task_status == 200, task_raw
            task_body = json.loads(task_raw)
            assert task_body["status"] == info["status"]
            assert task_body["status"] != "completed"
            assert task_body["result"]["result_branch"] == info["branch"]
            assert task_body["result"].get("acceptance") == info["acceptance"]
            assert task_body["result"].get("demo_completed") is not True
            assert task_body["result"].get("demo_completed") == info["demo_completed"]
            assert task_body["result"].get("final_verdict") == info["final_verdict"]
            assert "not an accepted result" in task_body["error"]
            if info["names_branch"]:
                assert info["branch"] in task_body["error"]
            else:
                assert info["branch"] not in task_body["error"]
            residual_tasks[kind] = task_body
        intake_open = _compose(
            project, "exec", "-T", "api",
            "find", "/app/.agentforge/intake", "-mindepth", "1", "-maxdepth", "1",
            env=demo_env, timeout=30,
        )
        assert intake_open.returncode == 0, intake_open.stderr
        assert intake_open.stdout.strip() == ""

        old_api = _compose(project, "ps", "-q", "api", env=demo_env, timeout=30).stdout.strip()
        recreated = subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"),
             "up", "-d", "--force-recreate", "api"],
            capture_output=True, text=True, timeout=600, check=False, cwd=ROOT, env=demo_env,
        )
        assert recreated.returncode == 0, recreated.stderr[-2000:]
        assert "--no-deps" not in recreated.args
        new_api = ""
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            new_api = _compose(project, "ps", "-q", "api", env=demo_env, timeout=30).stdout.strip()
            if new_api and new_api != old_api:
                try:
                    status, raw = _http("GET", "/api/v1/health")
                except OSError:
                    time.sleep(2)
                    continue
                if status == 200 and json.loads(raw).get("postgres") is True:
                    break
            time.sleep(2)
        else:
            pytest.fail("recreated API did not become ready")
        assert new_api != old_api
        status, raw = _http("GET", f"/api/v1/tasks/{demo_id}")
        restored = json.loads(raw)
        print("RESTORED", status, restored.get("status"), new_api)
        assert status == 200
        assert restored["status"] == "completed"
        assert restored["result"]["result_branch"] == branch
        restored_bundle = _fetch_bundle(persisted["task_id"])
        assert restored_bundle == before_bundle
        assert _bundle_refs(restored_bundle) == {f"refs/heads/{persisted['branch']}": persisted["tip"]}
        _assert_stored_bundle(project, demo_env, persisted["task_id"])
        for kind, info in residual.items():
            again_status, again_raw = _http("GET", f"/api/v1/tasks/{info['task_id']}")
            assert again_status == 200, again_raw
            assert json.loads(again_raw) == residual_tasks[kind]
            again_bundle = _fetch_bundle(info["task_id"])
            assert again_bundle == residual_bundles[kind]
            _assert_stored_bundle(project, demo_env, info["task_id"])
        failed_bundle = _http("GET", f"/api/v1/tasks/{failed_id}/bundle")
        assert failed_bundle[0] == 404
        absent = _compose(
            project, "exec", "-T", "-u", "10002", "api",
            "bash", "-c", f"test ! -e /var/lib/agentforge/results/{failed_id}.bundle",
            env=demo_env, timeout=30,
        )
        assert absent.returncode == 0, absent.stderr
        _import_restored_bundle(demo_env, persisted)
        for kind, info in residual.items():
            _import_noncompleted_bundle(demo_env, residual_tasks[kind], info)
        _cli_on_host_repository(project, demo_env)
    finally:
        if persisted_host is not None:
            shutil.rmtree(persisted_host, ignore_errors=True)
        subprocess.run(
            ["docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"),
             "down", "-v", "--remove-orphans"],
            capture_output=True, text=True, timeout=180, check=False, cwd=ROOT,
        )


_NONCOMPLETED_SCRIPT = r"""
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from src.api.task_manager import TaskManager, TaskStatus
from src.codebase_archive import import_archive, pack_repository
from src.harness.workspace import published_branch_name

ROOT = Path("/app")
DB = "/var/lib/agentforge/tasks.sqlite"
GIT = [
    "git",
    "-c", "user.email=you@example.com",
    "-c", "user.name=You",
    "-c", "commit.gpgsign=false",
]


def run(args, cwd=None):
    completed = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if completed.returncode != 0:
        sys.stderr.write(completed.stderr)
        sys.stderr.write(completed.stdout)
        raise SystemExit(completed.returncode)
    return completed


def make_repo(name):
    repo = Path("/tmp") / name
    if repo.exists():
        shutil.rmtree(repo)
    shutil.copytree(ROOT / "toy-repo", repo, ignore=shutil.ignore_patterns(".git"))
    run(["git", "init", "-b", "main"], cwd=repo)
    run([*GIT, "add", "-A"], cwd=repo)
    run([*GIT, "commit", "-m", "base"], cwd=repo)
    return repo


def commit_on_branch(intake, branch, relative, content):
    run(["git", "-C", str(intake), "checkout", "-b", branch])
    target = intake / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    git = ["git", "-C", str(intake), *GIT[1:]]
    run([*git, "add", "--", relative])
    run([*git, "commit", "-m", "result"])
    tip = subprocess.check_output(
        ["git", "-C", str(intake), "rev-parse", "HEAD"], text=True,
    ).strip()
    run(["git", "-C", str(intake), "checkout", "main"])
    return tip


def assert_bundle(task_id, branch, tip):
    path = Path("/var/lib/agentforge/results") / f"{task_id}.bundle"
    layered = Path("/app/.agentforge/results") / f"{task_id}.bundle"
    if not path.is_file() or layered.exists():
        raise SystemExit(f"bundle location is wrong for {task_id}")
    listed = subprocess.check_output(["git", "bundle", "list-heads", str(path)], text=True)
    lines = [line.strip() for line in listed.splitlines() if line.strip()]
    if lines != [f"{tip} refs/heads/{branch}"]:
        raise SystemExit("bundle refs " + repr(lines))


def describe(task, tip, relative, marker):
    result = task.result or {}
    branch = result.get("result_branch")
    return {
        "task_id": str(task.task_id),
        "branch": branch,
        "tip": tip,
        "status": task.status.value,
        "acceptance": result.get("acceptance"),
        "final_verdict": result.get("final_verdict"),
        "demo_completed": result.get("demo_completed"),
        "names_branch": bool(branch) and branch in (task.error or ""),
        "relative": relative,
        "marker": marker,
    }


def main():
    import os
    os.chdir("/app")
    manager = TaskManager()
    manager.bind(DB)
    source = make_repo("m13-source")
    blob = pack_repository(source)

    interrupted_copy = Path(import_archive(blob))
    interrupted = manager.create_task("record then stop", str(interrupted_copy))
    manager.update_status(interrupted.task_id, TaskStatus.RUNNING)
    interrupted_branch = published_branch_name(str(interrupted.task_id))
    interrupted_tip = commit_on_branch(
        interrupted_copy,
        interrupted_branch,
        "src/kept_interrupt.py",
        'def kept_interrupt() -> str:\n    return "held"\n',
    )
    manager.record_branch(interrupted.task_id, interrupted_branch)
    recorded = manager.get_task(interrupted.task_id)
    if recorded is None or recorded.status != TaskStatus.RUNNING:
        raise SystemExit("record_branch did not leave the task running")
    if recorded.result.get("demo_completed") is not False:
        raise SystemExit("record_branch marked the demo completed")
    if recorded.result.get("acceptance") != "not_run":
        raise SystemExit("record_branch changed acceptance")

    failed_copy = Path(import_archive(blob))
    failed = manager.create_task("rejected after the branch existed", str(failed_copy))
    manager.update_status(failed.task_id, TaskStatus.RUNNING)
    failed_branch = published_branch_name(str(failed.task_id))
    failed_tip = commit_on_branch(
        failed_copy,
        failed_branch,
        "src/kept_failed.py",
        'def kept_failed() -> str:\n    return "nope"\n',
    )
    message = f"Branch {failed_branch} was left for inspection and is not an accepted result."
    manager.set_error(
        failed.task_id,
        message,
        code="publish_rejected",
        result={
            "final_verdict": "FAIL",
            "error_code": "publish_rejected",
            "acceptance": "failed",
            "demo_completed": False,
            "result_branch": failed_branch,
            "note": message,
        },
    )
    rejected = manager.get_task(failed.task_id)
    if rejected is None or rejected.status != TaskStatus.FAILED:
        raise SystemExit("rejected task did not stay failed")
    if rejected.result.get("final_verdict") != "FAIL":
        raise SystemExit("rejected task was treated as accepted")
    if failed_copy.exists():
        raise SystemExit("failed intake was kept after the bundle was stored")
    assert_bundle(str(failed.task_id), failed_branch, failed_tip)

    open_copy = Path(import_archive(blob))
    opened = manager.create_task("branch written before the name was stored", str(open_copy))
    manager.update_status(opened.task_id, TaskStatus.RUNNING)
    opened_branch = published_branch_name(str(opened.task_id))
    opened_tip = commit_on_branch(
        open_copy,
        opened_branch,
        "src/kept_open.py",
        'def kept_open() -> str:\n    return "open"\n',
    )
    if (manager.get_task(opened.task_id).result or {}).get("result_branch"):
        raise SystemExit("unrecorded task already had a result branch")

    quiet_copy = Path(import_archive(blob))
    quiet = manager.create_task("failed before the name was stored", str(quiet_copy))
    manager.update_status(quiet.task_id, TaskStatus.RUNNING)
    quiet_branch = published_branch_name(str(quiet.task_id))
    quiet_tip = commit_on_branch(
        quiet_copy,
        quiet_branch,
        "src/kept_quiet.py",
        'def kept_quiet() -> str:\n    return "quiet"\n',
    )
    decoy = "agentforge/mentioned-only-in-the-error"
    quiet_message = f"Branch {decoy} was left for inspection and is not an accepted result."
    manager.set_error(
        quiet.task_id,
        quiet_message,
        code="publish_rejected",
        result={
            "final_verdict": "FAIL",
            "error_code": "publish_rejected",
            "acceptance": "failed",
            "demo_completed": False,
            "note": quiet_message,
        },
    )
    quiet_loaded = manager.get_task(quiet.task_id)
    if quiet_loaded is None or quiet_loaded.status != TaskStatus.FAILED:
        raise SystemExit("unrecorded failure did not stay failed")
    if quiet_loaded.result.get("result_branch") != quiet_branch:
        raise SystemExit("unrecorded failure did not record the intake ref")
    if quiet_loaded.result.get("result_branch") == decoy or decoy in (quiet_loaded.result.get("result_branch") or ""):
        raise SystemExit("unrecorded failure copied a branch name out of the error")
    if quiet_loaded.result.get("acceptance") != "failed" or quiet_loaded.result.get("final_verdict") != "FAIL":
        raise SystemExit("unrecorded failure changed the verdict")
    if quiet_loaded.result.get("demo_completed") is not False:
        raise SystemExit("unrecorded failure became a completed demo")
    if quiet_loaded.error != quiet_message or quiet_loaded.error_code != "publish_rejected":
        raise SystemExit("unrecorded failure rewrote the error")
    if quiet_copy.exists():
        raise SystemExit("unrecorded failure kept its intake")
    assert_bundle(str(quiet.task_id), quiet_branch, quiet_tip)

    manager.use_memory()
    restarted = TaskManager()
    count = restarted.bind(DB)
    if count != 2:
        raise SystemExit(f"expected two interrupted tasks, got {count}")
    loaded = restarted.get_task(interrupted.task_id)
    if loaded is None or loaded.status != TaskStatus.INTERRUPTED:
        raise SystemExit("restart did not interrupt the recorded task")
    if loaded.result.get("result_branch") != interrupted_branch:
        raise SystemExit("restart dropped the recorded branch")
    if loaded.result.get("demo_completed") is not False or loaded.result.get("acceptance") != "not_run":
        raise SystemExit("restart changed the recorded result into a success")
    if "not an accepted result" not in (loaded.error or "") or "did not succeed" not in (loaded.error or ""):
        raise SystemExit(loaded.error or "missing interrupt error")
    if interrupted_copy.exists():
        raise SystemExit("interrupted intake was kept after the bundle was stored")
    assert_bundle(str(interrupted.task_id), interrupted_branch, interrupted_tip)
    opened_loaded = restarted.get_task(opened.task_id)
    if opened_loaded is None or opened_loaded.status != TaskStatus.INTERRUPTED:
        raise SystemExit("restart did not interrupt the unrecorded task")
    if (opened_loaded.result or {}).get("result_branch") != opened_branch:
        raise SystemExit("restart did not record the branch that was already on the intake")
    if opened_loaded.result.get("demo_completed") is not None or opened_loaded.result.get("acceptance") is not None:
        raise SystemExit("restart invented acceptance for the unrecorded task")
    if opened_loaded.result.get("final_verdict") is not None:
        raise SystemExit("restart invented a verdict for the unrecorded task")
    opened_error = opened_loaded.error or ""
    if "did not succeed" not in opened_error or "not an accepted result" not in opened_error:
        raise SystemExit(opened_error or "missing interrupt error")
    if open_copy.exists():
        raise SystemExit("unrecorded intake was kept after the bundle was stored")
    assert_bundle(str(opened.task_id), opened_branch, opened_tip)
    restarted.use_memory()
    checkpoint = sqlite3.connect(DB)
    checkpoint.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    checkpoint.close()
    payload = {
        "interrupted": describe(
            loaded, interrupted_tip, "src/kept_interrupt.py", 'return "held"',
        ),
        "failed": describe(rejected, failed_tip, "src/kept_failed.py", 'return "nope"'),
        "recovered_interrupted": describe(
            opened_loaded, opened_tip, "src/kept_open.py", 'return "open"',
        ),
        "recovered_failed": describe(quiet_loaded, quiet_tip, "src/kept_quiet.py", 'return "quiet"'),
    }
    print("M13_JSON " + json.dumps(payload), flush=True)


main()
"""


def _record_noncompleted_bundles(project: str, env: dict[str, str]) -> dict[str, dict]:
    """Persist failed and interrupted bundles, then start the API again."""
    stopped = _compose(project, "stop", "api", env=env, timeout=90)
    assert stopped.returncode == 0, stopped.stderr[-2000:]
    ran = subprocess.run(
        [
            "docker", "compose", "-p", project, "-f", str(ROOT / "docker-compose.yml"),
            "run", "--rm", "--no-deps", "-T", "api", "python", "-",
        ],
        input=_NONCOMPLETED_SCRIPT,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        cwd=ROOT,
        env=env,
    )
    print("M13_SCRIPT", ran.returncode, ran.stdout[-2000:], ran.stderr[-2000:])
    assert ran.returncode == 0, ran.stderr[-2000:] + ran.stdout[-2000:]
    line = next(item for item in reversed(ran.stdout.splitlines()) if item.startswith("M13_JSON "))
    started = _compose(project, "start", "api", env=env, timeout=90)
    assert started.returncode == 0, started.stderr[-2000:]
    _wait_health()
    return json.loads(line.removeprefix("M13_JSON "))


def _import_noncompleted_bundle(env: dict[str, str], task: dict, info: dict) -> None:
    """Import a failed or interrupted bundle. The summary stays unsuccessful."""
    host = Path(tempfile.mkdtemp(prefix="agentforge-import-open-"))
    repo = host / "toy-copy"
    try:
        _init_repo(repo)
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        ran = subprocess.run(
            [
                sys.executable, "-m", "src.cli",
                "--import-task", str(task["task_id"]),
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False, env=env,
        )
        print("CLI_OPEN", ran.returncode, ran.stdout[-800:], ran.stderr[-400:])
        assert ran.returncode != 0, ran.stdout + ran.stderr
        body = json.loads(ran.stdout)
        result = task["result"]
        assert body["status"] == task["status"]
        assert body["status"] in {"failed", "interrupted"}
        assert body["error"] == task["error"]
        assert body["error_code"] == task["error_code"]
        assert body["result_branch"] == info["branch"]
        assert body["acceptance"] == result.get("acceptance")
        assert body["final_verdict"] == result.get("final_verdict")
        assert body["demo_completed"] is not True
        assert body["demo_completed"] == result.get("demo_completed")
        branch = str(info["branch"])
        assert subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip() == info["tip"]
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD"],
            text=True,
        ).strip() == "refs/heads/main"
        assert subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain"], text=True) == ""
        relative = str(info["relative"])
        assert not (repo / relative).exists()
        shown = subprocess.check_output(["git", "-C", str(repo), "show", f"{branch}:{relative}"], text=True)
        assert str(info["marker"]) in shown
    finally:
        shutil.rmtree(host, ignore_errors=True)


def _submit_cli_result(env: dict[str, str]) -> dict[str, str]:
    """Complete one intake task and install its branch. The host checkout is disposable."""
    host = Path(tempfile.mkdtemp(prefix="agentforge-persist-"))
    repo = host / "toy-copy"
    try:
        _init_repo(repo)
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        ran = subprocess.run(
            [
                sys.executable, "-m", "src.cli", "Add a kept helper before the API is recreated",
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
                "--change-path", "src/kept.py",
                "--change-content", 'def kept() -> str:\n    return "yes"\n',
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=180, check=False, env=env,
        )
        print("CLI_PERSIST", ran.returncode, ran.stdout[-1500:], ran.stderr[-400:])
        assert ran.returncode == 0, ran.stdout + ran.stderr
        body = json.loads(ran.stdout)
        branch = str(body["result_branch"])
        assert body["status"] == "completed"
        assert branch.startswith("agentforge/")
        tip = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip()
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert not (repo / "src" / "kept.py").exists()
        return {"host": str(host), "task_id": str(body["task_id"]), "branch": branch, "tip": tip}
    except Exception:
        shutil.rmtree(host, ignore_errors=True)
        raise


def _import_restored_bundle(env: dict[str, str], persisted: dict[str, str]) -> None:
    """Import the pre-recreate task into a new checkout. Do not push or move HEAD."""
    host = Path(tempfile.mkdtemp(prefix="agentforge-import-"))
    repo = host / "toy-copy"
    try:
        _init_repo(repo)
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        ran = subprocess.run(
            [
                sys.executable, "-m", "src.cli",
                "--import-task", persisted["task_id"],
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False, env=env,
        )
        print("CLI_RESTORED", ran.returncode, ran.stdout[-800:], ran.stderr[-400:])
        assert ran.returncode == 0, ran.stdout + ran.stderr
        body = json.loads(ran.stdout)
        branch = persisted["branch"]
        assert body["status"] == "completed"
        assert body["result_branch"] == branch
        assert subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip() == persisted["tip"]
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD"],
            text=True,
        ).strip() == "refs/heads/main"
        assert not (repo / "src" / "kept.py").exists()
        shown = subprocess.check_output(["git", "-C", str(repo), "show", f"{branch}:src/kept.py"], text=True)
        assert 'return "yes"' in shown
    finally:
        shutil.rmtree(host, ignore_errors=True)


def _assert_stored_bundle(project: str, env: dict[str, str], task_id: str) -> None:
    on_volume = _compose(
        project, "exec", "-T", "-u", "10002", "api",
        "bash", "-c", f"test -f /var/lib/agentforge/results/{task_id}.bundle",
        env=env, timeout=30,
    )
    assert on_volume.returncode == 0, on_volume.stderr
    writable = _compose(
        project, "exec", "-T", "-u", "10002", "api",
        "bash", "-c", f"test ! -e /app/.agentforge/results/{task_id}.bundle",
        env=env, timeout=30,
    )
    assert writable.returncode == 0, writable.stderr


def _fetch_bundle(task_id: str) -> bytes:
    status, payload = _http_bytes(f"/api/v1/tasks/{task_id}/bundle")
    assert status == 200, payload[:200]
    return payload


def _bundle_refs(payload: bytes) -> dict[str, str]:
    with tempfile.NamedTemporaryFile(prefix="agentforge-bundle-", delete=False) as handle:
        handle.write(payload)
        name = handle.name
    try:
        listed = subprocess.run(
            ["git", "bundle", "list-heads", name],
            capture_output=True, text=True, check=False, timeout=30,
        )
    finally:
        Path(name).unlink(missing_ok=True)
    assert listed.returncode == 0, listed.stderr
    refs: dict[str, str] = {}
    for line in listed.stdout.splitlines():
        sha, ref = line.split(maxsplit=1)
        refs[ref] = sha
    return refs


def _init_repo(repo: Path) -> None:
    shutil.copytree(ROOT / "toy-repo", repo, ignore=shutil.ignore_patterns(".git"))
    git = ["git", "-c", "user.email=you@example.com", "-c", "user.name=You", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git, "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", "demo baseline"], cwd=repo, check=True, capture_output=True)


def _http_bytes(path: str, key: str | None = KEY) -> tuple[int, bytes]:
    headers = {}
    if key is not None:
        headers["X-API-Key"] = key
    request = urllib.request.Request(f"{BASE_URL}{path}", headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def _cli_on_host_repository(project: str, env: dict[str, str]) -> None:
    """Submit a host git checkout through the CLI. Do not prepare it inside the API container."""
    host = Path(tempfile.mkdtemp(prefix="agentforge-cli-"))
    repo = host / "toy-copy"
    try:
        shutil.copytree(ROOT / "toy-repo", repo, ignore=shutil.ignore_patterns(".git"))
        git = ["git", "-c", "user.email=you@example.com", "-c", "user.name=You", "-c", "commit.gpgsign=false"]
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
        subprocess.run([*git, "add", "-A"], cwd=repo, check=True, capture_output=True)
        subprocess.run([*git, "commit", "-m", "demo baseline"], cwd=repo, check=True, capture_output=True)
        head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        bare = host / "remote.git"
        subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(bare)], check=True, capture_output=True)
        assert not (repo / "src" / "ping.py").exists()
        wrong = subprocess.run(
            [
                sys.executable, "-m", "src.cli", "Add a ping helper without a model",
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", "wrong-key",
                "--push",
                "--change-path", "src/ping.py",
                "--change-content", "def ping() -> str:\n    return \"pong\"\n",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False, env=env,
        )
        print("CLI_WRONG", wrong.returncode, wrong.stdout[-500:])
        assert wrong.returncode != 0, wrong.stdout + wrong.stderr
        wrong_body = json.loads(wrong.stdout)
        assert wrong_body["status"] == "failed"
        assert wrong_body["error_code"] == "unauthorized"
        blank = subprocess.run(
            [
                sys.executable, "-m", "src.cli", "Add a ping helper without a model",
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", "",
                "--change-path", "src/ping.py",
                "--change-content", "def ping() -> str:\n    return \"pong\"\n",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False, env=env,
        )
        assert blank.returncode != 0, blank.stdout + blank.stderr
        assert json.loads(blank.stdout)["error_code"] == "unauthorized"
        assert _local_refs(repo) == ""
        assert _remote_agentforge(bare) == ""
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        ran = subprocess.run(
            [
                sys.executable, "-m", "src.cli", "Add a ping helper without a model",
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
                "--change-path", "src/ping.py",
                "--change-content", "def ping() -> str:\n    return \"pong\"\n",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=180, check=False, env=env,
        )
        print("CLI", ran.returncode, ran.stdout[-1500:], ran.stderr[-500:])
        assert ran.returncode == 0, ran.stdout + ran.stderr
        body = json.loads(ran.stdout)
        assert body["status"] == "completed"
        assert body["demo_completed"] is True
        assert body["acceptance"] == "not_run"
        assert body["final_verdict"] is None
        assert body["result_branch"].startswith("agentforge/")
        assert "def ping" in body["code_diff"]
        branch = body["result_branch"]
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD"],
            text=True,
        ).strip() == "refs/heads/main"
        assert not (repo / "src" / "ping.py").exists()
        shown = subprocess.check_output(["git", "-C", str(repo), "show", f"{branch}:src/ping.py"], text=True)
        assert 'return "pong"' in shown
        local_tip = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip()
        print("LOCAL_BRANCH", branch, local_tip)
        assert _remote_sha(bare, branch) == ""
        tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()
        other = subprocess.check_output(
            [
                "git", "-C", str(repo),
                "-c", "user.email=you@example.com",
                "-c", "user.name=You",
                "-c", "commit.gpgsign=false",
                "commit-tree", tree, "-m", "conflict",
            ],
            text=True,
        ).strip()
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", f"refs/heads/{branch}", other],
            check=True,
            capture_output=True,
        )
        conflict = subprocess.run(
            [
                sys.executable, "-m", "src.cli",
                "--import-task", body["task_id"],
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
                "--push",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False, env=env,
        )
        print("CLI_CONFLICT", conflict.returncode, conflict.stdout[-800:])
        assert conflict.returncode != 0, conflict.stdout + conflict.stderr
        conflict_body = json.loads(conflict.stdout)
        assert conflict_body["status"] == "failed"
        assert conflict_body["error_code"] == "result_branch_conflict"
        assert subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip() == other
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert not (repo / "src" / "ping.py").exists()
        assert _remote_sha(bare, branch) == ""
        pushed = subprocess.run(
            [
                sys.executable, "-m", "src.cli", "Add a second helper without a model",
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
                "--push",
                "--change-path", "src/pong.py",
                "--change-content", "def pong() -> str:\n    return \"ping\"\n",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=180, check=False, env=env,
        )
        print("CLI_PUSH", pushed.returncode, pushed.stdout[-1200:], pushed.stderr[-400:])
        assert pushed.returncode == 0, pushed.stdout + pushed.stderr
        pushed_body = json.loads(pushed.stdout)
        pushed_branch = pushed_body["result_branch"]
        pushed_tip = subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{pushed_branch}"],
            text=True,
        ).strip()
        assert _remote_sha(bare, pushed_branch) == pushed_tip
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(
            ["git", "-C", str(repo), "symbolic-ref", "HEAD"], text=True,
        ).strip() == "refs/heads/main"
        assert not (repo / "src" / "ping.py").exists()
        assert not (repo / "src" / "pong.py").exists()
        remote_other = subprocess.check_output(
            [
                "git", "-C", str(repo),
                "-c", "user.email=you@example.com",
                "-c", "user.name=You",
                "-c", "commit.gpgsign=false",
                "commit-tree", tree, "-m", "remote conflict",
            ],
            text=True,
        ).strip()
        subprocess.run(
            ["git", "--git-dir", str(bare), "fetch", str(repo), f"{remote_other}:refs/conflict-tmp"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "--git-dir", str(bare), "update-ref", f"refs/heads/{pushed_branch}", remote_other],
            check=True,
            capture_output=True,
        )
        rejected = subprocess.run(
            [
                sys.executable, "-m", "src.cli",
                "--import-task", pushed_body["task_id"],
                "--codebase", str(repo),
                "--api-url", BASE_URL,
                "--api-key", KEY,
                "--push",
            ],
            cwd=ROOT, capture_output=True, text=True, timeout=60, check=False, env=env,
        )
        print("CLI_PUSH_REJECTED", rejected.returncode, rejected.stdout[-800:])
        assert rejected.returncode != 0, rejected.stdout + rejected.stderr
        rejected_body = json.loads(rejected.stdout)
        assert rejected_body["status"] == "failed"
        assert rejected_body["error_code"] == "result_branch_push_rejected"
        assert _remote_sha(bare, pushed_branch) == remote_other
        assert subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{pushed_branch}"],
            text=True,
        ).strip() == pushed_tip
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert not (repo / "src" / "pong.py").exists()
        intake = _compose(
            project, "exec", "-T", "api",
            "find", "/app/.agentforge/intake", "-mindepth", "1", "-maxdepth", "1",
            env=env, timeout=30,
        )
        print("INTAKE_LEFT", intake.stdout.strip())
        assert intake.returncode == 0, intake.stderr
        assert intake.stdout.strip() == ""
        kept = _compose(project, "exec", "-T", "api", "test", "-d", "/app/toy-repo", env=env, timeout=30)
        assert kept.returncode == 0
    finally:
        shutil.rmtree(host, ignore_errors=True)


def _remote_sha(bare: Path, branch: str) -> str:
    listed = subprocess.run(
        ["git", "ls-remote", str(bare), f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
        check=False,
    )
    text = listed.stdout.strip()
    return text.split()[0] if text else ""


def _remote_agentforge(bare: Path) -> str:
    listed = subprocess.run(
        ["git", "ls-remote", str(bare), "refs/heads/agentforge"],
        capture_output=True,
        text=True,
        check=False,
    )
    return listed.stdout.strip()


def _local_refs(repo: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/heads/agentforge"],
        capture_output=True,
        text=True,
        check=False,
    )
    return completed.stdout.strip()


def _read_sse(path: str) -> str:
    """Read the terminal SSE payload. A closed stream is not a host fallback."""
    conn = http.client.HTTPConnection("127.0.0.1", API_PORT, timeout=20)
    try:
        conn.request("GET", path, headers={"X-API-Key": KEY, "Accept": "text/event-stream"})
        response = conn.getresponse()
        chunks: list[bytes] = []
        while True:
            try:
                piece = response.read(512)
            except OSError:
                break
            if not piece:
                break
            chunks.append(piece)
            if b"task_complete" in b"".join(chunks):
                break
        return b"".join(chunks).decode(errors="replace")
    finally:
        conn.close()


def _wait_health() -> None:
    deadline = time.monotonic() + 180
    last = ""
    while time.monotonic() < deadline:
        try:
            status, raw = _http("GET", "/api/v1/health")
        except OSError:
            time.sleep(2)
            continue
        last = raw
        if status == 200:
            body = json.loads(raw)
            if body.get("postgres") is True and body.get("redis") is True and body.get("status") == "healthy":
                return
        time.sleep(2)
    pytest.fail(f"API health stayed unavailable or degraded: {last}")


def _wait_task(task_id: str) -> dict:
    deadline = time.monotonic() + 180
    last = ""
    while time.monotonic() < deadline:
        status, raw = _http("GET", f"/api/v1/tasks/{task_id}")
        assert status == 200, raw
        last = raw
        body = json.loads(raw)
        if body["status"] in {"completed", "failed", "interrupted"}:
            return body
        time.sleep(1)
    pytest.fail(f"task did not finish: {last}")
    return {}
