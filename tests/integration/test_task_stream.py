"""Live subscriptions, restart replay and terminal event IDs."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from src.api.task_manager import TaskEvent, TaskManager, TaskStatus, task_manager
from src.config import settings
from src.main import app


async def test_slow_and_fast_subscribers_receive_the_same_events_and_one_completion():
    manager = TaskManager()
    tid = manager.create_task("watch").task_id
    fast = manager.event_stream(tid)
    slow = manager.event_stream(tid)
    first = [asyncio.create_task(anext(stream)) for stream in (fast, slow)]
    await asyncio.sleep(0)
    await manager.emit_event(tid, TaskEvent(event="status_change", data={"status": "running"}))
    for event in await asyncio.wait_for(asyncio.gather(*first), 2):
        assert event.event == "status_change"
    await manager.emit_event(tid, TaskEvent(event="step_update", data={"step": 1}))
    assert (await anext(fast)).data == {"step": 1}
    completion = asyncio.create_task(anext(fast))
    await asyncio.sleep(0)
    manager.set_result(tid, {"final_verdict": "PASS"})
    assert (await asyncio.wait_for(completion, 2)).data["status"] == "completed"
    assert [e.event async for e in slow] == ["step_update", "task_complete"]
    assert await anext(fast, None) is None
    assert not manager._listeners


@pytest.mark.parametrize("status", [TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.INTERRUPTED])
async def test_waiter_wakes_without_a_final_progress_event(status):
    manager = TaskManager()
    tid = manager.create_task("wake").task_id
    stream = manager.event_stream(tid)
    waiter = asyncio.create_task(anext(stream))
    await asyncio.sleep(0)
    if status == TaskStatus.CANCELLED:
        manager.set_cancelled(tid)
    elif status == TaskStatus.INTERRUPTED:
        manager.mark_interrupted()
    else:
        manager.set_error(tid, "failed")
    event = await asyncio.wait_for(waiter, 2)
    if status == TaskStatus.INTERRUPTED:
        assert event.event == "interrupted"
        event = await anext(stream)
    assert event.event == "task_complete"
    assert event.data["status"] == status.value
    await manager.emit_event(tid, TaskEvent(event="late", data={}))
    assert all(e.event != "late" for e in manager.get_task(tid).events)
    assert await anext(stream, None) is None


async def test_disconnect_and_removal_release_listeners(tmp_path: Path):
    manager = TaskManager()
    manager.bind(str(tmp_path / "tasks.sqlite"))
    try:
        tid = manager.create_task("cleanup").task_id
        stream = manager.event_stream(tid)
        waiter = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not manager._listeners
        stream = manager.event_stream(tid)
        waiter = asyncio.create_task(anext(stream, None))
        await asyncio.sleep(0)
        manager.set_cancelled(tid)
        assert manager.delete_task(tid)
        assert await asyncio.wait_for(waiter, 2) is None
        assert not manager._listeners
    finally:
        manager.use_memory()


async def test_reader_follows_owner_in_sqlite(tmp_path: Path):
    owner, reader = TaskManager(), TaskManager()
    database = str(tmp_path / "tasks.sqlite")
    owner.bind(database)
    reader.bind(database, owner=False)
    try:
        tid = owner.create_task("watch").task_id
        stream = reader.event_stream(tid)
        waiter = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        await owner.emit_event(tid, TaskEvent(event="progress", data={"n": 1}))
        owner.set_cancelled(tid)
        assert (await asyncio.wait_for(waiter, 3)).data == {"n": 1}
        assert [e.event async for e in stream] == ["task_complete"]
    finally:
        reader.use_memory()
        owner.use_memory()


async def test_http_resume_from_durable_event_id_after_restart(tmp_path: Path, monkeypatch):
    database = str(tmp_path / "tasks.sqlite")
    monkeypatch.setattr(settings, "API_KEY", "stream-test")
    task_manager.bind(database)
    try:
        tid = task_manager.create_task("resume").task_id
        for n in (1, 2):
            await task_manager.emit_event(tid, TaskEvent(event="progress", data={"step": n}))
        task_manager.set_error(tid, "failed", code="task_failed")
        task_manager.bind(database)
        path = f"/api/v1/tasks/{tid}/stream"
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers={"X-API-Key": "stream-test"}
        ) as http:
            r = await http.get(path, headers={"Last-Event-ID": "1"})
            assert r.status_code == 200
            lines = r.text.splitlines()
            assert [line for line in lines if line.startswith("id:")] == ["id: 2", "id: 3"]
            assert [line for line in lines if line.startswith("event:")] == ["event: progress", "event: task_complete"]
            events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
            assert events[0] == {"step": 2}
            assert events[1]["error_code"] == "task_failed"
            for cursor, expected in [("3", 204), ("4", 400), ("-1", 422), ("bad", 422)]:
                assert (await http.get(path, headers={"Last-Event-ID": cursor})).status_code == expected
    finally:
        task_manager.use_memory()
