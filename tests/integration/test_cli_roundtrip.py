"""Run the CLI against a real loopback server and two independent Git trees."""
from __future__ import annotations

import asyncio
import socket
import subprocess
import uuid
from unittest.mock import AsyncMock

import pytest
import uvicorn

from src import cli, main
from src.config import settings


async def test_submit_detach_import_and_batch_delete_via_http(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(settings, "TASK_DB_PATH", str(tmp_path / "api.sqlite"))
    monkeypatch.setattr(settings, "API_KEY", "roundtrip-local-test")
    monkeypatch.setattr(settings, "DETERMINISTIC_EXECUTOR", True)
    monkeypatch.setattr(main, "init_db", AsyncMock(side_effect=OSError))
    repo = tmp_path / "project"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=test", "-c", "user.email=test@local", "-c", "commit.gpgsign=false", *args],
            cwd=repo, text=True,
        ).strip()

    git("init", "-b", "main")
    (repo / "base.py").write_text("base = 1\n")
    git("add", "base.py")
    git("commit", "-m", "base")
    head = git("rev-parse", "HEAD")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(main.app, log_config=None, access_log=False))
        serving = asyncio.create_task(server.serve(sockets=[listener]))

        async def call(*args):
            return await asyncio.to_thread(cli.execute, ["--api-url", url, "--api-key", settings.API_KEY, *args])

        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        pytest.fail("API server stopped during startup")
                    await asyncio.sleep(0.01)
            created = await call(
                "add helper", "--no-wait", "--codebase", str(repo),
                "--change-path", "helper.py", "--change-content", "answer = 42\n",
            )
            tid = created["task_id"]
            assert (await call("--get-task", tid))["task_id"] == tid
            assert not git("branch", "--list", "agentforge/*")
            result = await call("--wait-task", tid, "--codebase", str(repo), "--wait-timeout", "30")
            assert result["status"] == "completed" and result["acceptance"] == "not_run"
            assert result["final_verdict"] is None and result["demo_completed"]
            assert git("show", f"agentforge/{tid}:helper.py") == "answer = 42"
            assert git("rev-parse", "HEAD") == head
            assert git("status", "--porcelain") == ""
            assert (await call("--list-tasks"))["total"] == 1
            missing = str(uuid.uuid4())
            report = await call("--batch-delete", tid, missing, tid)
            assert report["status"] == "partial" and report["deleted"] == [tid]
            assert report["failed"][0]["error_code"] == "not_found"
            assert (await call("--list-tasks"))["total"] == 0
            assert not list((tmp_path / "results").glob("*.bundle"))
            assert git("show", f"agentforge/{tid}:helper.py") == "answer = 42"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 15)
