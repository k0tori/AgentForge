"""Web lifespan must own the worker lock exactly while its workers can run."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from src import main
from src.api.routes import tasks
from src.api.task_manager import TaskManager, TaskStatus, WorkerBusyError, task_manager
from src.config import settings


@pytest.mark.parametrize("database", ["available", "offline", "no_vectors"])
async def test_shutdown_drains_workers_releases_lock_and_preserves_terminal_rows(monkeypatch, tmp_path, database):
    path = str(tmp_path / "tasks.sqlite")
    monkeypatch.setattr(settings, "TASK_DB_PATH", path)
    monkeypatch.setattr(main, "init_db", AsyncMock(side_effect=OSError if database == "offline" else None))
    vectors = AsyncMock(side_effect=OSError if database == "no_vectors" else None)
    monkeypatch.setattr(main, "init_vector_tables", vectors)
    sweep = AsyncMock()
    monkeypatch.setattr(main, "sweep_upload_indexes", sweep)
    monkeypatch.setattr("src.retrieval.indexer.index_all", AsyncMock(return_value={}))
    monkeypatch.setattr(main, "close_redis", AsyncMock())
    monkeypatch.setattr(main, "engine", AsyncMock())
    started, drained = asyncio.Event(), asyncio.Event()

    async def worker(**kwargs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            assert task_manager.database_path == path
            drained.set()

    monkeypatch.setattr(tasks, "run_task", worker)
    next_owner = TaskManager()
    try:
        async with main.lifespan(main.app):
            with pytest.raises(WorkerBusyError):
                next_owner.bind(path)
            done = task_manager.create_task("done")
            task_manager.set_result(done.task_id, {"final_verdict": "PASS"})
            cancelled = task_manager.create_task("cancelled")
            task_manager.set_cancelled(cancelled.task_id)
            running = task_manager.create_task("running")
            assert tasks._spawn(running.task_id, running.intent, running.codebase_path, {})
            await asyncio.wait_for(started.wait(), 5)
            pending = task_manager.create_task("pending")
            index = main.app.state.index_task
        assert drained.is_set()
        assert not tasks._running_tasks and not tasks._background_tasks
        if database == "available":
            assert index is not None and index.done()
            sweep.assert_awaited_once()
        else:
            assert index is None
            sweep.assert_not_awaited()
        main.close_redis.assert_awaited_once()
        main.engine.dispose.assert_awaited_once()
        assert task_manager.database_path is None
        assert next_owner.bind(path) == 0
        for row in [running, pending]:
            restored = next_owner.get_task(row.task_id)
            assert restored.status == TaskStatus.INTERRUPTED
            assert [e.event for e in restored.events].count("interrupted") == 1
        assert next_owner.get_task(done.task_id).status == TaskStatus.COMPLETED
        assert next_owner.get_task(cancelled.task_id).status == TaskStatus.CANCELLED
    finally:
        next_owner.use_memory()
        task_manager.use_memory()


async def test_abnormal_lifespan_exit_also_releases_owner(monkeypatch, tmp_path):
    path = str(tmp_path / "tasks.sqlite")
    monkeypatch.setattr(settings, "TASK_DB_PATH", path)
    monkeypatch.setattr(main, "init_db", AsyncMock(side_effect=OSError))
    with pytest.raises(RuntimeError, match="aborted"):
        async with main.lifespan(main.app):
            raise RuntimeError("aborted")
    async with main.lifespan(main.app):
        assert task_manager.database_path == path
