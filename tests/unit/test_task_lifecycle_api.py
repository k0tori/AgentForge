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
import subprocess
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src import cli
from src.api.routes import tasks as tasks_route
from src.api.task_manager import TaskNotDeletableError, TaskState, TaskStatus, task_manager
from src.api.task_store import SqliteTaskStore
from src.config import Settings
from src.intake_lifecycle import (
    _remove_token,
    _store_bundle_file,
    delete_task_artifacts,
    materialize_origin_snapshot,
    save_origin_snapshot,
)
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
# Delete (M18): terminal-only, artifacts + row, side-channel records
# ---------------------------------------------------------------------------


def test_delete_task_manager_requires_terminal_and_removes_row():
    pending = _task("pending")
    with pytest.raises(TaskNotDeletableError):
        task_manager.delete_task(pending)
    assert task_manager.get_task(pending).status == TaskStatus.PENDING

    running = _task("running")
    task_manager.update_status(running, TaskStatus.RUNNING)
    with pytest.raises(TaskNotDeletableError):
        task_manager.delete_task(running)
    assert task_manager.get_task(running).status == TaskStatus.RUNNING

    cancelled = _task("cancelled")
    task_manager.set_cancelled(cancelled)
    assert task_manager.delete_task(cancelled) is True
    assert task_manager.get_task(cancelled) is None
    assert task_manager.delete_task(cancelled) is False

    done = _task("done")
    task_manager.set_result(done, {"final_verdict": "PASS"})
    assert task_manager.delete_task(done) is True
    assert task_manager.get_task(done) is None


def test_delete_task_artifacts_removes_only_this_tasks_files(tmp_path: Path):
    database = str(tmp_path / "tasks.sqlite")
    results = tmp_path / "results"
    results.mkdir()
    task_id = uuid.uuid4()
    other_id = uuid.uuid4()
    for name in (f"{task_id}.bundle", f"{task_id}.origin.bundle", f"{other_id}.bundle"):
        (results / name).write_bytes(b"bundle")
    token = _git_repo(tmp_path / ".agentforge" / "intake" / ("ab" * 16), {"src/keep.py": "x = 1\n"})
    sibling = tmp_path / ".agentforge" / "intake" / ("cd" * 16)
    sibling.mkdir()
    (sibling / "keep.txt").write_text("keep", encoding="utf-8")
    try:
        delete_task_artifacts(str(task_id), str(token), database_path=database, root=tmp_path)
        assert not (results / f"{task_id}.bundle").exists()
        assert not (results / f"{task_id}.origin.bundle").exists()
        assert (results / f"{other_id}.bundle").exists()
        assert not Path(token).exists()
        assert (sibling / "keep.txt").exists()
    finally:
        if Path(token).exists():
            _remove_token(Path(token))


def test_delete_task_artifacts_refuses_a_symlinked_results_dir(tmp_path: Path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    task_id = uuid.uuid4()
    kept = elsewhere / f"{task_id}.bundle"
    kept.write_bytes(b"bundle")
    try:
        (tmp_path / "results").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks on this platform")
    with pytest.raises(OSError):
        delete_task_artifacts(str(task_id), str(tmp_path / "repo"), database_path=str(tmp_path / "t.sqlite"))
    assert kept.exists()


def test_http_delete_terminal_task_then_404_and_pending_409(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("src.config.settings.ENABLE_PERSISTENCE", False)
    pending = _task("pending")
    refused = client.delete(f"/api/v1/tasks/{pending}")
    assert refused.status_code == 409
    assert task_manager.get_task(pending) is not None

    task_manager.set_error(pending, "boom", code="task_failed")
    deleted = client.delete(f"/api/v1/tasks/{pending}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert client.get(f"/api/v1/tasks/{pending}").status_code == 404
    assert client.delete(f"/api/v1/tasks/{pending}").status_code == 404

    cancelled = _task("cancelled")
    task_manager.set_cancelled(cancelled)
    assert client.delete(f"/api/v1/tasks/{cancelled}").status_code == 204
    assert client.delete(f"/api/v1/tasks/{uuid.uuid4()}").status_code == 404


def test_http_delete_running_task_is_refused_and_kept(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("src.config.settings.ENABLE_PERSISTENCE", False)
    running = _task("running")
    task_manager.update_status(running, TaskStatus.RUNNING)
    assert client.delete(f"/api/v1/tasks/{running}").status_code == 409
    kept = task_manager.get_task(running)
    assert kept is not None and kept.status == TaskStatus.RUNNING


def test_http_delete_requires_the_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.config.settings.API_KEY", _API_KEY)
    assert TestClient(app).delete(f"/api/v1/tasks/{uuid.uuid4()}").status_code == 401


def test_http_delete_removes_bundles_beside_the_bound_database(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr("src.config.settings.ENABLE_PERSISTENCE", False)
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    task_id = _task("with bundles")
    task_manager.set_result(task_id, {"final_verdict": "PASS"})
    results = tmp_path / "results"
    results.mkdir()
    other = uuid.uuid4()
    for name in (f"{task_id}.bundle", f"{task_id}.origin.bundle", f"{other}.bundle"):
        (results / name).write_bytes(b"bundle")

    assert client.delete(f"/api/v1/tasks/{task_id}").status_code == 204
    assert not (results / f"{task_id}.bundle").exists()
    assert not (results / f"{task_id}.origin.bundle").exists()
    assert (results / f"{other}.bundle").exists()
    assert task_manager.get_task(task_id) is None


# ---------------------------------------------------------------------------
# Batch delete (M24): per-id outcomes, no cross-id transaction
# ---------------------------------------------------------------------------


def test_http_batch_delete_mixed_outcomes_in_request_order(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("src.config.settings.ENABLE_PERSISTENCE", False)
    done = _task("done")
    task_manager.set_result(done, {"final_verdict": "PASS"})
    pending = _task("pending")
    running = _task("running")
    task_manager.update_status(running, TaskStatus.RUNNING)
    cancelled = _task("cancelled")
    task_manager.set_cancelled(cancelled)
    unknown = uuid.uuid4()

    response = client.post(
        "/api/v1/tasks/batch-delete",
        json={"task_ids": [str(done), str(pending), str(unknown), str(cancelled), str(running), str(done)]},
    )
    assert response.status_code == 200
    body = response.json()
    # The duplicate id is processed once; totals count de-duplicated ids.
    assert body["total"] == 5
    assert body["deleted"] == [str(done), str(cancelled)]
    failed = {entry["task_id"]: entry["error_code"] for entry in body["failed"]}
    assert failed == {
        str(pending): "not_terminal",
        str(unknown): "not_found",
        str(running): "not_terminal",
    }
    # Partial success is durable: deleted stay deleted, refused stay kept.
    assert task_manager.get_task(done) is None
    assert task_manager.get_task(cancelled) is None
    assert task_manager.get_task(pending) is not None
    assert task_manager.get_task(running).status == TaskStatus.RUNNING


def test_http_batch_delete_all_failed_is_still_a_200_summary(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr("src.config.settings.ENABLE_PERSISTENCE", False)
    unknown = uuid.uuid4()
    response = client.post("/api/v1/tasks/batch-delete", json={"task_ids": [str(unknown)]})
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] == []
    assert body["failed"][0]["error_code"] == "not_found"
    assert body["total"] == 1


def test_http_batch_delete_rejects_malformed_requests(client: TestClient):
    assert client.post("/api/v1/tasks/batch-delete", json={"task_ids": []}).status_code == 422
    too_many = {"task_ids": [str(uuid.uuid4()) for _ in range(101)]}
    assert client.post("/api/v1/tasks/batch-delete", json=too_many).status_code == 422
    assert client.post(
        "/api/v1/tasks/batch-delete", json={"task_ids": ["not-a-uuid"]}
    ).status_code == 422


def test_http_batch_delete_requires_the_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("src.config.settings.API_KEY", _API_KEY)
    response = TestClient(app).post(
        "/api/v1/tasks/batch-delete", json={"task_ids": [str(uuid.uuid4())]}
    )
    assert response.status_code == 401


def test_http_batch_delete_persistence_failure_is_per_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(tasks_route.settings, "ENABLE_PERSISTENCE", True)
    bad = _task("pg will fail")
    task_manager.set_result(bad, {"final_verdict": "PASS"})
    good = _task("pg fine")
    task_manager.set_result(good, {"final_verdict": "PASS"})
    async def flaky_delete(session, task_id):
        if task_id == bad:
            raise RuntimeError("database is down")
        return True

    monkeypatch.setattr(tasks_route.repo, "delete_task_records", flaky_delete)
    response = client.post(
        "/api/v1/tasks/batch-delete", json={"task_ids": [str(bad), str(good)]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] == [str(good)]
    assert body["failed"] == [
        {"task_id": str(bad), "error_code": "persistence_unavailable",
         "detail": "Persistence layer unavailable; task was kept"}
    ]
    assert task_manager.get_task(bad) is not None
    assert task_manager.get_task(good) is None


def test_http_batch_delete_artifact_failure_is_per_id(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    from src.api.task_manager import TaskDeletionError

    monkeypatch.setattr("src.config.settings.ENABLE_PERSISTENCE", False)
    bad = _task("artifacts stuck")
    task_manager.set_result(bad, {"final_verdict": "PASS"})
    good = _task("artifacts fine")
    task_manager.set_result(good, {"final_verdict": "PASS"})
    real_delete = task_manager.delete_task

    def flaky_delete(task_id):
        if task_id == bad:
            raise TaskDeletionError("cannot remove artifacts")
        return real_delete(task_id)

    monkeypatch.setattr(task_manager, "delete_task", flaky_delete)
    response = client.post(
        "/api/v1/tasks/batch-delete", json={"task_ids": [str(bad), str(good)]}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["deleted"] == [str(good)]
    assert body["failed"][0]["task_id"] == str(bad)
    assert body["failed"][0]["error_code"] == "artifact_failed"
    assert task_manager.get_task(bad) is not None
    assert task_manager.get_task(good) is None


# ---------------------------------------------------------------------------
# Bundle retention sweep (M19)
# ---------------------------------------------------------------------------


def _backdate(task_id: uuid.UUID, finished_at: datetime) -> None:
    task = task_manager.get_task(task_id)
    assert task is not None
    task.completed_at = finished_at
    assert task_manager._store is not None
    task_manager._store.upsert(task)


def _write_bundles(results: Path, task_id: uuid.UUID) -> list[Path]:
    paths = [results / f"{task_id}.bundle", results / f"{task_id}.origin.bundle"]
    for path in paths:
        path.write_bytes(b"bundle")
    return paths


def test_bundle_retention_default_is_disabled():
    assert Settings.model_fields["RESULT_BUNDLE_RETENTION_DAYS"].default == 0
    assert Settings.model_fields["RESULT_BUNDLE_MAX_TOTAL_BYTES"].default == 0
    assert Settings.model_fields["RESULT_BUNDLE_MAX_FILE_BYTES"].default == 0


def test_bundle_sweep_is_a_noop_without_a_bound_store():
    assert task_manager.cleanup_expired_bundles() == {
        "expired": 0, "orphans": 0, "oversized": 0, "kept": 0, "quota": 0, "failed": 0
    }


def test_bundle_sweep_expires_old_terminal_and_orphans_only(tmp_path: Path):
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)

    old_done = _task("old done")
    task_manager.set_result(old_done, {"final_verdict": "PASS"})
    _backdate(old_done, now - timedelta(days=31))
    old_failed = _task("old failed")
    task_manager.set_error(old_failed, "boom", code="task_failed")
    _backdate(old_failed, now - timedelta(days=31))
    boundary = _task("exactly at retention")
    task_manager.set_result(boundary, {"final_verdict": "PASS"})
    _backdate(boundary, now - timedelta(days=30))
    recent = _task("recent")
    task_manager.set_result(recent, {"final_verdict": "PASS"})
    running = _task("running")
    task_manager.update_status(running, TaskStatus.RUNNING)

    results = tmp_path / "results"
    results.mkdir()
    watched = {
        label: _write_bundles(results, tid)
        for label, tid in (
            ("old_done", old_done), ("old_failed", old_failed), ("boundary", boundary),
            ("recent", recent), ("running", running),
        )
    }
    orphan_id = uuid.uuid4()
    orphan_files = _write_bundles(results, orphan_id)
    foreign = results / "keep.txt"
    foreign.write_text("not a bundle", encoding="utf-8")
    odd_name = results / "random.bundle"
    odd_name.write_bytes(b"bundle")

    stats = task_manager.cleanup_expired_bundles(now=now, retention_days=30)

    assert stats == {"expired": 4, "orphans": 2, "oversized": 0, "kept": 6, "quota": 0, "failed": 0}
    for label in ("old_done", "old_failed"):
        assert all(not path.exists() for path in watched[label]), label
    assert all(not path.exists() for path in orphan_files)
    for label in ("boundary", "recent", "running"):
        assert all(path.exists() for path in watched[label]), label
    assert foreign.exists() and odd_name.exists()

    # Retention disabled: nothing terminal expires, and no orphans remain.
    _backdate(recent, now - timedelta(days=365))
    assert task_manager.cleanup_expired_bundles(now=now, retention_days=0) == {
        "expired": 0, "orphans": 0, "oversized": 0, "kept": 6, "quota": 0, "failed": 0
    }
    assert all(path.exists() for path in watched["recent"])


def _write_sized(results: Path, task_id: uuid.UUID, size: int) -> list[Path]:
    paths = [results / f"{task_id}.bundle", results / f"{task_id}.origin.bundle"]
    for path in paths:
        path.write_bytes(b"x" * size)
    return paths


def test_bundle_quota_evicts_whole_oldest_tasks_first(tmp_path: Path):
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    old = _task("quota old")
    task_manager.set_result(old, {"final_verdict": "PASS"})
    _backdate(old, now - timedelta(days=2))
    recent = _task("quota recent")
    task_manager.set_result(recent, {"final_verdict": "PASS"})
    _backdate(recent, now - timedelta(days=1))
    running = _task("quota running")
    task_manager.update_status(running, TaskStatus.RUNNING)

    results = tmp_path / "results"
    results.mkdir()
    old_files = _write_sized(results, old, 200)
    recent_files = _write_sized(results, recent, 200)
    _write_sized(results, running, 200)

    # Total is 1200 bytes. Removing one 200-byte file would meet a 1000 cap,
    # but eviction is per task: both of the oldest task's bundles go.
    stats = task_manager.cleanup_expired_bundles(now=now, retention_days=0, max_total_bytes=1000)
    assert stats["quota"] == 2
    assert stats["kept"] == 4
    assert all(not path.exists() for path in old_files)
    assert all(path.exists() for path in recent_files)


def test_bundle_quota_never_evicts_running_tasks(tmp_path: Path):
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    old = _task("quota evictable")
    task_manager.set_result(old, {"final_verdict": "PASS"})
    running = _task("quota protected")
    task_manager.update_status(running, TaskStatus.RUNNING)
    results = tmp_path / "results"
    results.mkdir()
    old_files = _write_sized(results, old, 200)
    running_files = _write_sized(results, running, 200)

    # Cap below the protected running files alone: evict what is evictable,
    # then stop — the quota stays exceeded rather than touching running work.
    stats = task_manager.cleanup_expired_bundles(retention_days=0, max_total_bytes=100)
    assert stats["quota"] == 2
    assert stats["kept"] == 2
    assert all(not path.exists() for path in old_files)
    assert all(path.exists() for path in running_files)


def test_bundle_quota_tie_breaks_by_task_id(tmp_path: Path):
    database = str(tmp_path / "tasks.sqlite")
    finished = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    store = SqliteTaskStore(database)
    for number in (1, 2):
        store.upsert(
            TaskState(
                task_id=uuid.UUID(int=number),
                status=TaskStatus.COMPLETED,
                created_at=finished,
                completed_at=finished,
            )
        )
    store.close()
    task_manager.bind(database)
    results = tmp_path / "results"
    results.mkdir()
    first_files = _write_sized(results, uuid.UUID(int=1), 100)
    second_files = _write_sized(results, uuid.UUID(int=2), 100)

    stats = task_manager.cleanup_expired_bundles(retention_days=0, max_total_bytes=200)
    assert stats["quota"] == 2
    assert all(not path.exists() for path in first_files)
    assert all(path.exists() for path in second_files)


def test_create_task_route_enforces_bundle_quota(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr("src.config.settings.RESULT_BUNDLE_MAX_TOTAL_BYTES", 500)
    monkeypatch.setattr("src.config.settings.RESULT_BUNDLE_RETENTION_DAYS", 0)
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    old = _task("quota old via route")
    task_manager.set_result(old, {"final_verdict": "PASS"})
    _backdate(old, datetime.now(UTC) - timedelta(days=2))
    recent = _task("quota recent via route")
    task_manager.set_result(recent, {"final_verdict": "PASS"})
    results = tmp_path / "results"
    results.mkdir()
    _write_sized(results, old, 200)
    recent_files = _write_sized(results, recent, 200)

    created = client.post(
        "/api/v1/tasks/",
        json={
            "intent": "trigger the quota sweep",
            "codebase": {"type": "local_path", "path": "./toy-repo"},
            "options": {"executor": "pge"},
        },
    )
    assert created.status_code == 202
    assert not (results / f"{old}.bundle").exists()
    assert all(path.exists() for path in recent_files)


def test_expired_terminal_task_ids_uses_sqlite_terminal_time(tmp_path: Path):
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    old_done = _task("expired done")
    task_manager.set_result(old_done, {"final_verdict": "PASS"})
    _backdate(old_done, now - timedelta(days=31))
    old_failed = _task("expired failed")
    task_manager.set_error(old_failed, "boom", code="task_failed")
    _backdate(old_failed, now - timedelta(days=31))
    old_cancelled = _task("expired cancelled")
    task_manager.set_cancelled(old_cancelled)
    _backdate(old_cancelled, now - timedelta(days=31))
    boundary = _task("exactly at retention")
    task_manager.set_result(boundary, {"final_verdict": "PASS"})
    _backdate(boundary, now - timedelta(days=30))
    recent = _task("recent")
    task_manager.set_result(recent, {"final_verdict": "PASS"})
    running = _task("running")
    task_manager.update_status(running, TaskStatus.RUNNING)

    expired = task_manager.expired_terminal_task_ids(now=now, retention_days=30)
    assert set(expired) == {old_done, old_failed, old_cancelled}
    # Retention disabled (the default) expires nothing.
    assert task_manager.expired_terminal_task_ids(now=now, retention_days=0) == []


def test_expired_terminal_task_ids_noop_in_memory_mode():
    finished = _task("finished in memory")
    task_manager.set_result(finished, {"final_verdict": "PASS"})
    assert (
        task_manager.expired_terminal_task_ids(
            now=datetime.now(UTC) + timedelta(days=365), retention_days=30
        )
        == []
    )


def test_persistence_retention_default_is_disabled():
    assert Settings.model_fields["PERSISTENCE_RETENTION_DAYS"].default == 0


def test_store_bundle_file_refuses_payloads_over_the_per_file_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    destination = tmp_path / "results" / "x.bundle"
    monkeypatch.setattr("src.config.settings.RESULT_BUNDLE_MAX_FILE_BYTES", 5)
    assert _store_bundle_file(destination, b"123456") is False
    assert not destination.exists()
    # Exactly at the cap is stored; the cap is a strict greater-than.
    assert _store_bundle_file(destination, b"12345") is True
    assert destination.read_bytes() == b"12345"
    # Disabled cap stores anything the export ceiling already allowed.
    monkeypatch.setattr("src.config.settings.RESULT_BUNDLE_MAX_FILE_BYTES", 0)
    assert _store_bundle_file(tmp_path / "results" / "y.bundle", b"123456") is True


def test_bundle_sweep_evicts_oversized_terminal_files_only(tmp_path: Path):
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    done = _task("oversized done")
    task_manager.set_result(done, {"final_verdict": "PASS"})
    running = _task("oversized running")
    task_manager.update_status(running, TaskStatus.RUNNING)
    results = tmp_path / "results"
    results.mkdir()
    big_result = results / f"{done}.bundle"
    big_result.write_bytes(b"x" * 300)
    small_origin = results / f"{done}.origin.bundle"
    small_origin.write_bytes(b"x" * 100)
    running_origin = results / f"{running}.origin.bundle"
    running_origin.write_bytes(b"x" * 300)

    stats = task_manager.cleanup_expired_bundles(retention_days=0, max_file_bytes=200)
    assert stats["oversized"] == 1
    assert stats["kept"] == 2
    # Per-file cap: only the oversized file goes, its small sibling stays.
    assert not big_result.exists()
    assert small_origin.exists()
    # A running task's oversized origin is exempt until it terminates.
    assert running_origin.exists()

    # Cap disabled: nothing is oversized.
    assert task_manager.cleanup_expired_bundles(retention_days=0, max_file_bytes=0)["oversized"] == 0
    assert small_origin.exists()


def test_create_task_route_sweeps_expired_bundles(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setattr("src.config.settings.RESULT_BUNDLE_RETENTION_DAYS", 30)
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    old = _task("expired before create")
    task_manager.set_result(old, {"final_verdict": "PASS"})
    _backdate(old, datetime.now(UTC) - timedelta(days=31))
    results = tmp_path / "results"
    results.mkdir()
    (bundle,) = _write_bundles(results, old)[:1]
    assert bundle.exists()

    created = client.post(
        "/api/v1/tasks/",
        json={
            "intent": "trigger the sweep",
            "codebase": {"type": "local_path", "path": "./toy-repo"},
            "options": {"executor": "pge"},
        },
    )
    assert created.status_code == 202
    assert not bundle.exists()
    assert task_manager.get_task(uuid.UUID(created.json()["task_id"])) is not None


# ---------------------------------------------------------------------------
# Origin snapshot (M17): rebuild a settled intake for retry
# ---------------------------------------------------------------------------


def _git_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir(parents=True, exist_ok=True)
    git = ["git", "-C", str(path), "-c", "user.email=test@local", "-c", "user.name=test", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True)
    for relative, content in files.items():
        target = path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", "origin"], check=True, capture_output=True)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()


def _git_text(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def test_origin_snapshot_roundtrip_rebuilds_a_clean_intake(tmp_path: Path):
    token = tmp_path / ".agentforge" / "intake" / ("ab" * 16)
    head = _git_repo(token, {"src/keep.py": "value = 1\n"})
    database = str(tmp_path / "tasks.sqlite")
    task_id = str(uuid.uuid4())

    assert save_origin_snapshot(task_id, str(token), database_path=database, root=tmp_path) is True
    bundle = tmp_path / "results" / f"{task_id}.origin.bundle"
    assert bundle.is_file()
    # The temporary export ref is gone from the source intake again.
    assert _git_text(token, "for-each-ref", "refs/heads/agentforge/origin-*") == ""

    # A later HEAD must not move the stored snapshot.
    (token / "src" / "later.py").write_text("later = True\n", encoding="utf-8")
    git = ["git", "-C", str(token), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*git, "add", "-A"], check=True, capture_output=True)
    subprocess.run([*git, "commit", "-qm", "later"], check=True, capture_output=True)
    assert save_origin_snapshot(task_id, str(token), database_path=database, root=tmp_path) is False

    rebuilt = materialize_origin_snapshot(task_id, database_path=database, root=tmp_path)
    assert rebuilt is not None
    assert rebuilt.parent == tmp_path / ".agentforge" / "intake"
    assert rebuilt.name != token.name
    assert len(rebuilt.name) == 32
    assert (rebuilt / "src" / "keep.py").read_text(encoding="utf-8") == "value = 1\n"
    assert not (rebuilt / "src" / "later.py").exists()
    assert _git_text(rebuilt, "rev-parse", "HEAD") == head
    assert _git_text(rebuilt, "status", "--porcelain") == ""


def test_origin_snapshot_skips_direct_paths_and_tampered_bundles(tmp_path: Path):
    repo = tmp_path / "repo"
    _git_repo(repo, {"src/keep.py": "value = 1\n"})
    database = str(tmp_path / "tasks.sqlite")
    task_id = str(uuid.uuid4())
    # Not under .agentforge/intake/<token>: direct paths need no snapshot.
    assert save_origin_snapshot(task_id, str(repo), database_path=database) is False
    assert materialize_origin_snapshot(task_id, database_path=database, root=tmp_path) is None

    token = tmp_path / ".agentforge" / "intake" / ("cd" * 16)
    _git_repo(token, {"src/keep.py": "value = 1\n"})
    assert save_origin_snapshot(task_id, str(token), database_path=database, root=tmp_path) is True
    bundle = tmp_path / "results" / f"{task_id}.origin.bundle"
    bundle.write_bytes(b"not a bundle")
    assert materialize_origin_snapshot(task_id, database_path=database, root=tmp_path) is None
    # No partial token was left behind by the failed rebuild.
    assert [entry.name for entry in (tmp_path / ".agentforge" / "intake").iterdir()] == [token.name]


def _wait_for_status(task_id: uuid.UUID, timeout: float = 10.0) -> TaskStatus:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = task_manager.get_task(task_id)
        if task is not None and task.status in (
            TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED,
        ):
            return task.status
        time.sleep(0.05)
    raise AssertionError(f"task {task_id} did not reach a terminal status")


@pytest.mark.parametrize("durable", [True, False])
def test_an_upload_is_claimed_once_but_replay_survives_settlement(client, tmp_path, monkeypatch, durable):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.config.settings.DETERMINISTIC_EXECUTOR", True)
    database = str(tmp_path / "tasks.sqlite")
    if durable:
        task_manager.bind(database)
    token = tmp_path / ".agentforge" / "intake" / uuid.uuid4().hex
    _git_repo(token, {"foo.py": "a = 1\n"})
    spawned = []
    monkeypatch.setattr(tasks_route, "_spawn", lambda *args: spawned.append(args))
    body = {
        "intent": "demo",
        "codebase": {"path": str(token)},
        "options": {"executor": "deterministic", "idempotency_key": "once"},
    }
    first = client.post("/api/v1/tasks/", json=body)
    assert first.status_code == 202
    tid = uuid.UUID(first.json()["task_id"])
    assert client.post("/api/v1/tasks/", json=body).json()["task_id"] == str(tid)
    second = {**body, "options": {"executor": "pge"}}
    assert client.post("/api/v1/tasks/", json=second).status_code == 409
    assert token.exists()
    task_manager.set_cancelled(tid)
    assert not token.exists()
    if durable:
        task_manager.bind(database)
    replay = client.post("/api/v1/tasks/", json=body)
    assert replay.status_code == 202
    assert replay.json()["task_id"] == str(tid)
    assert replay.json()["status"] == "cancelled"
    assert client.post("/api/v1/tasks/", json={**body, "intent": "changed"}).status_code == 409
    assert client.post("/api/v1/tasks/", json=second).status_code == 409
    assert len(spawned) == 1


def test_retry_keeps_a_retained_intake_and_rolls_back_unclaimed_copies(client, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    database = str(tmp_path / "tasks.sqlite")
    task_manager.bind(database)
    root = tmp_path / ".agentforge" / "intake"
    token = root / uuid.uuid4().hex
    _git_repo(token, {"foo.py": "a = 1\n"})
    tid = _task(codebase_path=str(token), options={"executor": "deterministic"})
    assert save_origin_snapshot(str(tid), str(token), database_path=database)
    with monkeypatch.context() as patch:
        patch.setattr(task_manager, "_settle_intake", lambda task: None)
        task_manager.set_error(tid, "retained")
    (token / "leftover").write_text("old task only")
    path = f"/api/v1/tasks/{tid}/retry"
    monkeypatch.setattr("src.config.settings.DETERMINISTIC_EXECUTOR", False)
    assert client.post(path).status_code == 403
    assert list(root.iterdir()) == [token]
    monkeypatch.setattr("src.config.settings.DETERMINISTIC_EXECUTOR", True)
    task_manager.bind(database, owner=False)
    assert client.post(path).status_code == 503
    assert list(root.iterdir()) == [token]
    task_manager.bind(database)
    with monkeypatch.context() as patch:
        def fail_create(**kwargs):
            raise sqlite3.OperationalError("test write failure")

        patch.setattr(task_manager, "create_task", fail_create)
        assert client.post(path).status_code == 503
    assert list(root.iterdir()) == [token]
    monkeypatch.setattr(tasks_route, "_spawn", lambda *args: None)
    response = client.post(path)
    assert response.status_code == 202
    new_id = uuid.UUID(response.json()["task_id"])
    fresh = Path(task_manager.get_task(new_id).codebase_path)
    assert fresh != token and (fresh / "foo.py").is_file()
    assert not (fresh / "leftover").exists()
    task_manager.set_cancelled(new_id)
    assert not fresh.exists()
    assert (token / "leftover").read_text() == "old task only"
    _remove_token(token)


def test_http_retry_rebuilds_a_settled_intake_from_the_origin_snapshot(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    intake_root = Path.cwd() / ".agentforge" / "intake"
    token = intake_root / uuid.uuid4().hex
    _git_repo(token, {"src/keep.py": "value = 1\n"})
    seen: list[tuple[str, bool]] = []

    async def fake_run_task(**kwargs):
        codebase_path = kwargs["codebase_path"]
        seen.append((codebase_path, (Path(codebase_path) / "src" / "keep.py").exists()))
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
    try:
        created = client.post(
            "/api/v1/tasks/",
            json={
                "intent": "retry me from the snapshot",
                "codebase": {"type": "local_path", "path": str(token)},
                "options": {"executor": "pge"},
            },
        )
        assert created.status_code == 202
        first_id = uuid.UUID(created.json()["task_id"])
        assert _wait_for_status(first_id) == TaskStatus.FAILED
        # Terminal settlement removed the original intake copy...
        assert not token.exists()
        # ...but the origin snapshot taken at creation remains.
        assert (tmp_path / "results" / f"{first_id}.origin.bundle").is_file()

        retried = client.post(f"/api/v1/tasks/{first_id}/retry")
        assert retried.status_code == 202
        second_id = uuid.UUID(retried.json()["task_id"])
        assert second_id != first_id
        assert _wait_for_status(second_id) == TaskStatus.FAILED
        rebuilt_path = task_manager.get_task(second_id).codebase_path
        assert rebuilt_path != str(token)
        assert Path(rebuilt_path).parent == intake_root.resolve()

        # Chain: retrying the retried task rebuilds again from its snapshot.
        again = client.post(f"/api/v1/tasks/{second_id}/retry")
        assert again.status_code == 202
        third_id = uuid.UUID(again.json()["task_id"])
        assert _wait_for_status(third_id) == TaskStatus.FAILED

        assert [present for _path, present in seen] == [True, True, True]
        assert len({path for path, _present in seen}) == 3
    finally:
        for path, _present in seen:
            candidate = Path(path)
            if candidate.exists():
                _remove_token(candidate)
        if token.exists():
            _remove_token(token)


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


def test_cli_delete_task_reports_deleted_and_exits_zero(monkeypatch, capsys):
    task_id = "33333333-3333-3333-3333-333333333333"

    def fake_open(request, timeout=60):
        del timeout
        assert request.get_method() == "DELETE"
        assert request.full_url.endswith(f"/tasks/{task_id}")
        return _Response(204, b"")

    monkeypatch.setattr(cli.urllib.request, "urlopen", fake_open)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--delete-task", task_id, "--api-key", "k"])
    assert exc.value.code == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "deleted"
    assert shown["task_id"] == task_id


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
