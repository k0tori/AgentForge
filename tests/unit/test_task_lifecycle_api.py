"""Task lifecycle skeleton: list, cancel and retry (ROADMAP M16).

Covers the manager/store layer (memory and SQLite, including the
``options_json`` migration of a pre-M16 database) and the HTTP layer.
Cancel/retry must never rewrite a terminal row, and a cancelled task is
not a success.
"""
from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.routes import tasks as tasks_route
from src.api.task_manager import TaskStatus, task_manager
from src.api.task_store import SqliteTaskStore
from src.main import app

_API_KEY = "test-api-key"


@pytest.fixture(autouse=True)
def _memory_manager():
    task_manager.use_memory()
    yield
    task_manager.use_memory()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.config.settings.API_KEY", _API_KEY)
    return TestClient(app, headers={"X-API-Key": _API_KEY})


def _task(intent: str = "change it", **kwargs) -> uuid.UUID:
    return task_manager.create_task(intent, kwargs.pop("codebase_path", "./toy-repo"), **kwargs).task_id


# ---------------------------------------------------------------------------
# Manager / store: list
# ---------------------------------------------------------------------------


def test_list_tasks_memory_newest_first_with_filter_and_total():
    first = _task("first")
    second = _task("second")
    task_manager.set_error(second, "boom", code="task_failed")

    rows, total = task_manager.list_tasks()
    assert [row.task_id for row in rows] == [second, first]
    assert total == 2

    rows, total = task_manager.list_tasks(status=TaskStatus.FAILED)
    assert [row.task_id for row in rows] == [second]
    assert total == 1

    rows, total = task_manager.list_tasks(limit=1, offset=1)
    assert [row.task_id for row in rows] == [first]
    assert total == 2


def test_list_tasks_sqlite_roundtrip_keeps_options(tmp_path: Path):
    db = str(tmp_path / "tasks.sqlite")
    task_manager.bind(db)
    task_id = _task("with options", options={"executor": "pge"})
    task_manager.set_error(task_id, "nope", code="task_failed")

    rows, total = task_manager.list_tasks(status=TaskStatus.FAILED)
    assert total == 1
    assert rows[0].task_id == task_id
    assert rows[0].options == {"executor": "pge"}

    task_manager.use_memory()
    task_manager.bind(db)
    fresh = task_manager.get_task(task_id)
    assert fresh is not None
    assert fresh.options == {"executor": "pge"}


def test_old_database_without_options_column_migrates(tmp_path: Path):
    db = tmp_path / "old.sqlite"
    conn = sqlite3.connect(db)
    conn.execute(
        """
        CREATE TABLE tasks (
            task_id TEXT PRIMARY KEY, status TEXT NOT NULL, intent TEXT NOT NULL,
            codebase_path TEXT NOT NULL, created_at TEXT NOT NULL, completed_at TEXT,
            result_json TEXT, error TEXT, error_code TEXT,
            events_json TEXT NOT NULL, idempotency_key TEXT UNIQUE, request_hash TEXT
        )
        """
    )
    task_id = str(uuid.uuid4())
    conn.execute(
        "INSERT INTO tasks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            task_id, "failed", "old row", "./toy-repo",
            "2026-01-01T00:00:00+00:00", None, None, "boom", "task_failed", "[]", None, None,
        ),
    )
    conn.commit()
    conn.close()

    store = SqliteTaskStore(str(db))
    try:
        loaded = store.get(task_id)
        assert loaded is not None
        assert loaded.intent == "old row"
        assert loaded.options is None
        rows, total = store.list_tasks(status="failed"), store.count_tasks(status="failed")
        assert [row.task_id for row in rows] == [loaded.task_id]
        assert total == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Manager: cancel semantics
# ---------------------------------------------------------------------------


def test_set_cancelled_pending_once_and_never_terminal():
    task_id = _task()
    assert task_manager.set_cancelled(task_id, executor="pge") is True
    cancelled = task_manager.get_task(task_id)
    assert cancelled.status == TaskStatus.CANCELLED
    assert cancelled.error_code == "task_cancelled"
    assert cancelled.result["acceptance"] == "cancelled"
    assert cancelled.result["final_verdict"] == "FAIL"
    assert cancelled.result["demo_completed"] is False
    # Second cancel is a no-op, and a completed task cannot be cancelled.
    assert task_manager.set_cancelled(task_id) is False

    done_id = _task("done")
    task_manager.set_result(done_id, {"final_verdict": "PASS"})
    assert task_manager.set_cancelled(done_id) is False
    assert task_manager.get_task(done_id).status == TaskStatus.COMPLETED


# ---------------------------------------------------------------------------
# HTTP: list
# ---------------------------------------------------------------------------


def test_http_list_empty_then_filter_and_paging(client: TestClient):
    empty = client.get("/api/v1/tasks/")
    assert empty.status_code == 200
    assert empty.json() == {"tasks": [], "total": 0, "limit": 50, "offset": 0}

    first = _task("first")
    second = _task("second")
    task_manager.set_error(second, "boom", code="task_failed")

    page = client.get("/api/v1/tasks/", params={"limit": 1, "offset": 1})
    assert page.status_code == 200
    body = page.json()
    assert body["total"] == 2
    assert [item["task_id"] for item in body["tasks"]] == [str(first)]
    # A list row must not embed the full result payload.
    assert "result" not in body["tasks"][0]
    assert body["tasks"][0]["intent"] == "first"

    failed = client.get("/api/v1/tasks/", params={"status": "failed"})
    assert [item["task_id"] for item in failed.json()["tasks"]] == [str(second)]
    assert failed.json()["tasks"][0]["error_code"] == "task_failed"


def test_http_list_rejects_bad_status_and_limit(client: TestClient):
    assert client.get("/api/v1/tasks/", params={"status": "bogus"}).status_code == 422
    assert client.get("/api/v1/tasks/", params={"limit": 0}).status_code == 422
    assert client.get("/api/v1/tasks/", params={"limit": 201}).status_code == 422
    assert client.get("/api/v1/tasks/", params={"offset": -1}).status_code == 422


def test_http_list_requires_the_api_key(client: TestClient):
    assert TestClient(app).get("/api/v1/tasks/").status_code == 401


# ---------------------------------------------------------------------------
# HTTP: cancel
# ---------------------------------------------------------------------------


def test_http_cancel_pending_then_idempotent_and_terminal_untouched(client: TestClient):
    task_id = _task()
    first = client.post(f"/api/v1/tasks/{task_id}/cancel")
    assert first.status_code == 200
    assert first.json()["status"] == "cancelled"
    assert first.json()["error_code"] == "task_cancelled"

    again = client.post(f"/api/v1/tasks/{task_id}/cancel")
    assert again.status_code == 200
    assert again.json()["status"] == "cancelled"

    done_id = _task("done")
    task_manager.set_result(done_id, {"final_verdict": "PASS"})
    done = client.post(f"/api/v1/tasks/{done_id}/cancel")
    assert done.status_code == 200
    assert done.json()["status"] == "completed"

    assert client.post(f"/api/v1/tasks/{uuid.uuid4()}/cancel").status_code == 404


async def test_http_cancel_running_task_unwinds_the_worker(monkeypatch: pytest.MonkeyPatch):
    started = asyncio.Event()
    unwound = asyncio.Event()

    async def fake_run_task(**_kwargs):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            unwound.set()
        return {"final_verdict": "PASS"}  # pragma: no cover - never reached

    monkeypatch.setattr(tasks_route, "run_task", fake_run_task)
    task_id = _task("long running")
    assert tasks_route._spawn(task_id, "long running", "./toy-repo", {"executor": "pge"})
    await asyncio.wait_for(started.wait(), timeout=5)

    response = await tasks_route.cancel_task(task_id)
    assert response.status == "cancelled"
    assert response.error_code == "task_cancelled"
    assert unwound.is_set()
    stored = task_manager.get_task(task_id)
    assert stored.status == TaskStatus.CANCELLED


# ---------------------------------------------------------------------------
# HTTP: retry
# ---------------------------------------------------------------------------


def test_http_retry_failed_task_creates_new_task_with_same_options(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    async def fake_run_task(**_kwargs):
        return {
            "final_verdict": "FAIL",
            "error_code": "task_failed",
            "error": "still broken",
            "acceptance": "failed",
            "executor": "pge",
            "demo_completed": False,
            "result_branch": None,
        }

    monkeypatch.setattr(tasks_route, "run_task", fake_run_task)
    old_id = _task("retry me", options={"executor": "pge"})
    task_manager.set_error(old_id, "still broken", code="task_failed")

    created = client.post(f"/api/v1/tasks/{old_id}/retry")
    assert created.status_code == 202
    new_id = uuid.UUID(created.json()["task_id"])
    assert new_id != old_id
    retried = task_manager.get_task(new_id)
    assert retried.intent == "retry me"
    assert retried.options == {"executor": "pge"}

    for _ in range(50):
        current = task_manager.get_task(new_id)
        if current.status in (TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.COMPLETED):
            break
        time.sleep(0.1)
    assert task_manager.get_task(new_id).status == TaskStatus.FAILED
    # The original row is untouched by the retry.
    assert task_manager.get_task(old_id).error_code == "task_failed"


def test_http_retry_rejects_non_retryable_and_missing_codebase(
    client: TestClient, tmp_path: Path
):
    done_id = _task("done")
    task_manager.set_result(done_id, {"final_verdict": "PASS"})
    assert client.post(f"/api/v1/tasks/{done_id}/retry").status_code == 409

    missing = str(tmp_path / "gone")
    gone_id = _task("gone", codebase_path=missing, options={"executor": "pge"})
    task_manager.set_error(gone_id, "boom", code="task_failed")
    rejected = client.post(f"/api/v1/tasks/{gone_id}/retry")
    assert rejected.status_code == 409
    assert "no longer available" in rejected.json()["detail"]

    assert client.post(f"/api/v1/tasks/{uuid.uuid4()}/retry").status_code == 404


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_cli_list_tasks_prints_listed_and_exits_zero(monkeypatch, capsys):
    seen: list[str] = []

    def fake_open(request, timeout=60):
        del timeout
        seen.append(request.full_url)
        body = {
            "tasks": [
                {
                    "task_id": "11111111-1111-1111-1111-111111111111",
                    "status": "failed",
                    "intent": "add sk-secretvalue thing",
                    "error_code": "task_failed",
                    "result_branch": None,
                    "created_at": "2026-12-13T00:00:00+00:00",
                }
            ],
            "total": 1,
            "limit": 5,
            "offset": 0,
        }
        return _Response(200, json.dumps(body).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--list-tasks", "--status", "failed", "--limit", "5", "--api-key", "k"])
    assert exc.value.code == 0
    assert "status=failed" in seen[0] and "limit=5" in seen[0]
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "listed"
    assert shown["tasks"][0]["status"] == "failed"
    assert "sk-" not in shown["tasks"][0]["intent"]


def test_cli_cancel_task_reports_cancelled(monkeypatch, capsys):
    task_id = "22222222-2222-2222-2222-222222222222"

    def fake_open(request, timeout=60):
        del timeout
        assert request.get_method() == "POST"
        assert request.full_url.endswith(f"/tasks/{task_id}/cancel")
        body = {
            "task_id": task_id,
            "status": "cancelled",
            "error_code": "task_cancelled",
            "error": "The task was cancelled by request. It was not completed and did not succeed.",
            "result": {"final_verdict": "FAIL", "acceptance": "cancelled", "demo_completed": False},
        }
        return _Response(200, json.dumps(body).encode())

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--cancel-task", task_id, "--api-key", "k"])
    # Cancelled is not a success outcome, so the run-style exit code stays 1.
    assert exc.value.code == 1
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "cancelled"
    assert shown["error_code"] == "task_cancelled"


def test_cli_unauthorized_list_is_a_failed_summary(monkeypatch, capsys):
    def fake_open(request, timeout=60):
        del request, timeout
        raise cli.urllib.error.HTTPError(
            url="http://127.0.0.1:8000/api/v1/tasks/",
            code=401,
            msg="unauthorized",
            hdrs=None,
            fp=io.BytesIO(b'{"detail":"Invalid or missing API key"}'),
        )

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--list-tasks", "--api-key", "wrong"])
    assert exc.value.code == 1
    assert json.loads(capsys.readouterr().out)["error_code"] == "unauthorized"
