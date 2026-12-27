"""Persistence against a real PostgreSQL (design doc 12.1).

Everything else in the storage test suite runs on SQLite, which is fine for
repository semantics but proves nothing about the two things PostgreSQL is here
for: **JSONB** and **TIMESTAMPTZ**.  This module closes that gap.

Marked ``integration`` so it is deselected by default, and it skips itself when
no database is reachable.  Rows are written under a freshly generated task id
and deleted afterwards, so it is safe to point at a development database.

    docker-compose up -d postgres
    pytest -m integration tests/integration/test_persistence_pg.py
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from src.config import settings
from src.storage import repositories as repo
from src.storage.persistence import PersistenceRecorder


@pytest.fixture
async def pg_factory():
    """Session factory bound to the configured PostgreSQL, or skip."""
    engine = create_async_engine(settings.DATABASE_URL, echo=False)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
    except Exception as exc:  # pragma: no cover - depends on the environment
        await engine.dispose()
        # Connection strings and driver messages can contain credentials.
        pytest.skip(f"PostgreSQL setup unavailable ({type(exc).__name__})")

    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _purge(factory, task_id: uuid.UUID) -> None:
    """Delete every row this test created, children first (no ON DELETE CASCADE)."""
    statements = (
        "DELETE FROM contracts WHERE sprint_id IN (SELECT id FROM sprints WHERE task_id = :t)",
        "DELETE FROM evaluations WHERE task_id = :t",
        "DELETE FROM traces WHERE task_id = :t",
        "DELETE FROM agent_eval_scores WHERE task_id = :t",
        "DELETE FROM sprints WHERE task_id = :t",
        "DELETE FROM tasks WHERE id = :t",
    )
    async with factory() as session:
        for statement in statements:
            await session.execute(text(statement), {"t": task_id})
        await session.commit()


@pytest.mark.integration
async def test_full_task_lifecycle_round_trips_through_postgres(pg_factory):
    """Drive the recorder through a whole task and read every table back."""
    recorder = PersistenceRecorder(enabled=True, session_factory=pg_factory)
    task_id = uuid.uuid4()

    try:
        assert await recorder.task_started(
            task_id=task_id,
            intent="Add a Tag resource with Note-Tag many-to-many",
            codebase_path="/tmp/af-pg/clean-toy",
            options={"model": "deepseek-flash"},
        )

        plan = [
            {"id": 1, "description": "Tag model and link table", "criteria": []},
            {"id": 2, "description": "Note-Tag relationship", "criteria": []},
        ]
        assert await recorder.plan_recorded({"task_id": str(task_id), "plan": plan})

        state = {
            "task_id": str(task_id),
            "plan": plan,
            "current_sprint": 1,
            "sprint_contract": [
                {"id": "c1", "description": "Tag model exists", "status": "PASS", "evidence": "45 passed"},
                {"id": "c2", "description": "Tests pass", "status": "FAIL", "evidence": "1 passed / 33 failed"},
            ],
            "retry_count": 1,
            "final_verdict": "FAIL",
            "dimension_scores": {"code_quality": 40.0, "test_coverage": 10.0},
            "blocking_issues": [{"issue": "link table used a Core Table"}],
        }
        assert await recorder.evaluation_recorded(state)

        assert await recorder.task_finished(
            {
                "task_id": str(task_id),
                "final_verdict": "FAIL",
                "structured_trace": {
                    "trace_id": "trace-1",
                    "task_id": str(task_id),
                    "timeline": [
                        {
                            "step": 1,
                            "agent": "generator",
                            "action": "generate",
                            "sprint": 1,
                            "verdict": "",
                            "score": 0.0,
                            "tool_calls": [
                                {"tool": "write_file", "args": {"path": "src/models/tag.py"}, "result": "ok"}
                            ],
                        }
                    ],
                    "summary": {"total_steps": 1, "final_verdict": "FAIL"},
                },
                "cost_breakdown": {"total": {"tokens": 849622, "estimated_cost_cny": 0.9437}},
            },
            duration_ms=428_000,
        )

        async with pg_factory() as session:
            task = await repo.get_task(session, task_id)
            assert task is not None
            assert task.status == "failed"
            assert task.completed_at is not None
            # options is JSONB: a dict must come back as a dict, not a string.
            assert task.options == {"model": "deepseek-flash"}

            sprints = await repo.list_sprints(session, task_id)
            assert [s.sprint_number for s in sprints] == [1, 2]
            assert sprints[0].status == "failed"
            assert sprints[0].retry_count == 1

            contracts = await repo.list_contracts(session, sprints[0].id)
            assert {c.description: c.status for c in contracts} == {
                "Tag model exists": "PASS",
                "Tests pass": "FAIL",
            }
            # The structured criterion survives the JSONB round trip.
            assert contracts[0].acceptance_criteria["id"] == "c1"
            assert contracts[0].evidence == {"text": "45 passed"}

            evaluations = await repo.list_evaluations(session, task_id)
            assert len(evaluations) == 1
            assert evaluations[0].dimensions == {"code_quality": 40.0, "test_coverage": 10.0}
            assert evaluations[0].blocking_issues == [{"issue": "link table used a Core Table"}]
            assert evaluations[0].non_blocking_issues is None
            # TIMESTAMPTZ: the value must come back tz-aware.
            assert evaluations[0].created_at.tzinfo is not None

            trace = await repo.get_latest_trace(session, task_id)
            assert trace is not None
            assert trace.total_tokens == 849622
            assert trace.total_duration_ms == 428_000
            assert trace.estimated_cost_cny == pytest.approx(0.9437)
            # JSONB round-trips the nested document intact.
            assert trace.trace_data["trace_id"] == "trace-1"
            assert trace.trace_data["summary"] == {"total_steps": 1, "final_verdict": "FAIL"}
            assert trace.trace_data["timeline"][0]["tool_calls"][0]["tool"] == "write_file"

            scores = await repo.list_agent_eval_scores(session, task_id)
            assert scores == []
    finally:
        await _purge(pg_factory, task_id)


@pytest.mark.integration
async def test_contract_status_default_is_enforced_by_the_database(pg_factory):
    """Default-FAIL has to hold even for SQL that bypasses the ORM.

    The Python default only covers ORM writes; this inserts directly and omits
    ``status`` entirely, which is what a migration or a manual fix-up would do.
    """
    task_id = uuid.uuid4()
    try:
        async with pg_factory() as session:
            await repo.create_task(session, task_id=task_id, user_intent="x")
            sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")
            await session.commit()
            sprint_id = sprint.id

        async with pg_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO contracts (id, sprint_id, description, acceptance_criteria, created_at) "
                    "VALUES (gen_random_uuid(), :sprint_id, 'no status given', '{}'::jsonb, NOW())"
                ),
                {"sprint_id": sprint_id},
            )
            await session.commit()

        async with pg_factory() as session:
            contracts = await repo.list_contracts(session, sprint_id)
            assert [c.status for c in contracts] == ["FAIL"]
    finally:
        await _purge(pg_factory, task_id)


@pytest.mark.integration
async def test_recorder_survives_a_dead_database(monkeypatch):
    """The side-channel promise, checked against a genuinely unreachable host.

    Port 1 is reserved and nothing listens there, so this exercises the real
    connection-failure path rather than a mocked exception.
    """
    engine = create_async_engine(
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:1/agentforge",
        echo=False,
    )
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    recorder = PersistenceRecorder(enabled=True, session_factory=factory)

    try:
        assert await recorder.task_started(task_id=uuid.uuid4(), intent="x") is False
        assert await recorder.task_finished({"task_id": str(uuid.uuid4())}) is False
    finally:
        await engine.dispose()
