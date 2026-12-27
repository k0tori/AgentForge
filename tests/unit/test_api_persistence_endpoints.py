"""Tests for the persistence-backed read endpoints (batch 2.4).

The handlers are called directly with a session rather than through
``TestClient``.  ``TestClient`` would drag in the app lifespan (which indexes
the toy repo for RAG) and hand asyncpg connections across event loops — both
irrelevant to what is being tested here, and both a source of flakiness.  A
separate test asserts the routes are actually mounted.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from src.api.routes.tasks import get_task_evaluations, get_task_trace, replay_task
from src.config import settings
from src.main import app
from src.storage import repositories as repo


@pytest.fixture
async def session(monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", True)
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        yield s
    await engine.dispose()


def test_both_endpoints_are_mounted():
    """The handlers are useless if the routes are not registered."""
    paths = app.openapi()["paths"]
    assert "/api/v1/tasks/{task_id}/trace" in paths
    assert "/api/v1/tasks/{task_id}/eval" in paths
    assert "/api/v1/tasks/{task_id}/replay" in paths


# ---------------------------------------------------------------------------
# GET /tasks/{id}/trace
# ---------------------------------------------------------------------------


async def test_trace_endpoint_returns_the_persisted_trace(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    await repo.save_trace(
        session,
        task_id=task_id,
        trace_data={
            "trace_id": "t-1",
            "task_id": str(task_id),
            "timeline": [
                {
                    "step": 1,
                    "agent": "generator",
                    "action": "generate",
                    "sprint": 1,
                    "verdict": "",
                    "score": 0.0,
                    "tool_calls": [{"tool": "write_file", "args": {"path": "src/models/tag.py"}, "result": "ok"}],
                }
            ],
            "summary": {"total_steps": 1, "final_verdict": "PASS"},
        },
        total_tokens=849622,
        total_duration_ms=428_000,
        estimated_cost_cny=0.9437,
    )
    await session.commit()

    response = await get_task_trace(task_id, session=session)

    assert response.task_id == task_id
    assert response.trace_id == "t-1"
    assert response.total_tokens == 849622
    assert response.total_duration_ms == 428_000
    assert response.estimated_cost_cny == pytest.approx(0.9437)
    assert response.summary == {"total_steps": 1, "final_verdict": "PASS"}
    assert response.trace[0]["tool_calls"][0]["tool"] == "write_file"


async def test_trace_endpoint_still_reads_a_legacy_list_shaped_row(session: AsyncSession):
    """Rows written before the structured trace existed must not break the API.

    They hold the Generator's raw per-call log as a bare list.  There is no
    timeline or summary to give, but the endpoint should stay readable rather
    than 500 — and replay says "not replayable" rather than pretending.
    """
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    await repo.save_trace(
        session,
        task_id=task_id,
        trace_data=[{"tool_name": "read_file", "args": {}, "result": "x"}],  # type: ignore[arg-type]
        total_tokens=10,
    )
    await session.commit()

    response = await get_task_trace(task_id, session=session)

    assert response.trace_id is None
    assert response.summary == {}
    assert response.trace == [{"tool_name": "read_file", "args": {}, "result": "x"}]


async def test_trace_endpoint_returns_the_latest_trace(session: AsyncSession):
    from datetime import timedelta

    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    first = await repo.save_trace(session, task_id=task_id, trace_data={"summary": {"n": 1}}, total_tokens=1)
    second = await repo.save_trace(session, task_id=task_id, trace_data={"summary": {"n": 2}}, total_tokens=2)
    # Both flushes can land in the same stored timestamp tick; make the
    # intended ordering explicit instead of depending on insert timing.
    second.created_at = first.created_at + timedelta(seconds=1)
    await session.commit()

    response = await get_task_trace(task_id, session=session)

    assert response.total_tokens == 2
    assert response.summary == {"n": 2}


async def test_trace_endpoint_404s_when_nothing_was_recorded(session: AsyncSession):
    """A task that exists but has no trace is a 404, not an empty 200."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    await session.commit()

    with pytest.raises(HTTPException) as excinfo:
        await get_task_trace(task_id, session=session)
    assert excinfo.value.status_code == 404


async def test_trace_endpoint_503s_when_persistence_is_disabled(session: AsyncSession, monkeypatch):
    """A deployment with persistence off must say so, not claim "not found"."""
    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", False)

    with pytest.raises(HTTPException) as excinfo:
        await get_task_trace(uuid.uuid4(), session=session)
    assert excinfo.value.status_code == 503
    assert "ENABLE_PERSISTENCE" in excinfo.value.detail


async def test_trace_endpoint_503s_when_the_database_fails(monkeypatch):
    """A read failure is a 503: the database is a side channel, not the app."""

    class ExplodingSession:
        async def execute(self, *_args, **_kwargs):
            raise RuntimeError("connection reset")

    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", True)

    with pytest.raises(HTTPException) as excinfo:
        await get_task_trace(uuid.uuid4(), session=ExplodingSession())  # type: ignore[arg-type]
    assert excinfo.value.status_code == 503


# ---------------------------------------------------------------------------
# GET /tasks/{id}/eval
# ---------------------------------------------------------------------------


async def test_eval_endpoint_returns_evaluations_with_sprint_numbers(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint_one = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="models")
    sprint_two = await repo.save_sprint(session, task_id=task_id, sprint_number=2, goal="routes")

    await repo.save_evaluation(
        session,
        task_id=task_id,
        sprint_id=sprint_one.id,
        verdict="FAIL",
        dimensions={"code_quality": 40.0},
        blocking_issues=[{"issue": "tests fail"}],
    )
    await repo.save_evaluation(session, task_id=task_id, sprint_id=sprint_two.id, verdict="PASS")
    await session.commit()

    response = await get_task_evaluations(task_id, session=session)

    assert response.task_id == task_id
    assert [(e.sprint_number, e.verdict) for e in response.evaluations] == [(1, "FAIL"), (2, "PASS")]
    assert response.evaluations[0].dimensions == {"code_quality": 40.0}
    assert response.evaluations[0].blocking_issues == [{"issue": "tests fail"}]
    # Still NULL in storage, so it must stay None here rather than becoming [].
    assert response.evaluations[0].non_blocking_issues is None


async def test_eval_endpoint_returns_an_empty_list_for_a_task_without_evaluations(session: AsyncSession):
    """Unlike the trace endpoint, "no evaluations yet" is a legitimate answer."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    await session.commit()

    response = await get_task_evaluations(task_id, session=session)

    assert response.evaluations == []


async def test_eval_endpoint_503s_when_persistence_is_disabled(session: AsyncSession, monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", False)

    with pytest.raises(HTTPException) as excinfo:
        await get_task_evaluations(uuid.uuid4(), session=session)
    assert excinfo.value.status_code == 503


# ---------------------------------------------------------------------------
# POST /tasks/{id}/replay
# ---------------------------------------------------------------------------


async def _seed_trace(session: AsyncSession, trace_data: dict) -> uuid.UUID:
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    await repo.save_trace(session, task_id=task_id, trace_data=trace_data, total_tokens=1)
    await session.commit()
    return task_id


async def test_replay_endpoint_reports_structural_only_without_a_workspace(session: AsyncSession):
    """No workspace_root → tool calls cannot be re-run, and it must say so.

    ``STRUCTURAL_ONLY`` is the honest verdict: nothing was verified, so this is
    not a pass.
    """
    task_id = await _seed_trace(
        session,
        {
            "timeline": [
                {
                    "step": 1,
                    "agent": "generator",
                    "action": "generate",
                    "sprint": 1,
                    "tool_calls": [{"tool": "read_file", "args": {"path": "/gone/x.py"}, "result": "x"}],
                }
            ],
            "summary": {},
        },
    )

    response = await replay_task(task_id, request=None, session=session)

    assert response.task_id == task_id
    assert response.verdict == "STRUCTURAL_ONLY"
    assert response.consistency["replayed"] == 0
    assert response.consistency["unavailable"] == 1
    assert response.steps_replayed == 1


async def test_replay_endpoint_skips_write_tools(session: AsyncSession):
    """Replay must never mutate anything, so write tools are skipped, not run."""
    task_id = await _seed_trace(
        session,
        {
            "timeline": [
                {
                    "step": 1,
                    "agent": "generator",
                    "action": "generate",
                    "sprint": 1,
                    "tool_calls": [
                        {"tool": "write_file", "args": {"path": "/tmp/x", "content": "boom"}, "result": "ok"}
                    ],
                }
            ],
            "summary": {},
        },
    )

    response = await replay_task(task_id, request=None, session=session)

    assert response.consistency["skipped"] == 1
    assert response.consistency["replayed"] == 0
    assert response.steps[0]["calls"][0]["status"] == "skipped_side_effect"


async def test_replay_endpoint_404s_without_a_trace(session: AsyncSession):
    with pytest.raises(HTTPException) as excinfo:
        await replay_task(uuid.uuid4(), request=None, session=session)
    assert excinfo.value.status_code == 404


async def test_replay_endpoint_503s_when_persistence_is_disabled(session: AsyncSession, monkeypatch):
    monkeypatch.setattr(settings, "ENABLE_PERSISTENCE", False)

    with pytest.raises(HTTPException) as excinfo:
        await replay_task(uuid.uuid4(), request=None, session=session)
    assert excinfo.value.status_code == 503
