"""Tests for the repository layer, against in-memory SQLite.

SQLite rather than PostgreSQL on purpose: these tests are about the *contract*
of the repository functions (what they write, what they return, what they
refuse), not about PostgreSQL behaviour.  The Postgres-specific parts — JSONB,
TIMESTAMPTZ, UUID — are pinned in ``test_storage_models.py`` by compiling DDL.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from src.storage import repositories as repo


@pytest.fixture
async def session():
    """A fresh in-memory database per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        yield s

    await engine.dispose()


# ---------------------------------------------------------------------------
# tasks
# ---------------------------------------------------------------------------


async def test_create_task_round_trip(session: AsyncSession):
    task_id = uuid.uuid4()
    created = await repo.create_task(
        session,
        task_id=task_id,
        user_intent="Add a Tag resource",
        codebase_path="/tmp/toy",
        options={"model": "deepseek-flash"},
    )
    await session.commit()

    assert created.id == task_id
    assert created.status == "pending"
    assert created.completed_at is None

    fetched = await repo.get_task(session, task_id)
    assert fetched is not None
    assert fetched.user_intent == "Add a Tag resource"
    assert fetched.options == {"model": "deepseek-flash"}


async def test_ensure_task_is_idempotent(session: AsyncSession):
    """The API and run_task both create the same task; the second must not explode."""
    task_id = uuid.uuid4()

    first = await repo.ensure_task(session, task_id=task_id, user_intent="first", codebase_path="/a")
    second = await repo.ensure_task(session, task_id=task_id, user_intent="second", codebase_path="/b")
    await session.commit()

    assert first.id == second.id
    # The original row wins — ensure_task must not silently overwrite intent.
    assert second.user_intent == "first"
    assert len(await repo.list_sprints(session, task_id)) == 0


async def test_update_task_status_stamps_completion(session: AsyncSession):
    from datetime import UTC, datetime

    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")

    stamp = datetime.now(UTC)
    updated = await repo.update_task_status(session, task_id=task_id, status="completed", completed_at=stamp)
    await session.commit()

    assert updated is not None
    assert updated.status == "completed"
    assert updated.completed_at == stamp


async def test_update_task_status_on_missing_task_returns_none(session: AsyncSession):
    """Not an error: persistence may have started after the task was created."""
    assert await repo.update_task_status(session, task_id=uuid.uuid4(), status="failed") is None


# ---------------------------------------------------------------------------
# sprints
# ---------------------------------------------------------------------------


async def test_save_sprint_upserts_instead_of_appending(session: AsyncSession):
    """A replan re-runs the same sprint number; rows must not pile up."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")

    first = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="models")
    second = await repo.save_sprint(
        session,
        task_id=task_id,
        sprint_number=1,
        goal="models, take two",
        status="failed",
        retry_count=2,
    )
    await session.commit()

    assert first.id == second.id
    assert second.goal == "models, take two"
    assert second.retry_count == 2
    assert len(await repo.list_sprints(session, task_id)) == 1


async def test_list_sprints_is_ordered_by_number(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    for number in (3, 1, 2):
        await repo.save_sprint(session, task_id=task_id, sprint_number=number, goal=f"s{number}")
    await session.commit()

    numbers = [s.sprint_number for s in await repo.list_sprints(session, task_id)]
    assert numbers == [1, 2, 3]


async def test_get_sprint_returns_none_when_absent(session: AsyncSession):
    assert await repo.get_sprint(session, task_id=uuid.uuid4(), sprint_number=1) is None


# ---------------------------------------------------------------------------
# contracts
# ---------------------------------------------------------------------------


async def test_save_contract_defaults_to_fail(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")

    contract = await repo.save_contract(session, sprint_id=sprint.id, description="tag model exists")
    await session.commit()

    assert contract.status == "FAIL"
    assert contract.evidence is None


async def test_replace_sprint_contract_clears_stale_rows(session: AsyncSession):
    """A retry re-evaluates the same sprint; old criteria must not survive."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")

    await repo.replace_sprint_contract(
        session,
        sprint_id=sprint.id,
        criteria=[{"id": "c1", "description": "old", "status": "FAIL"}],
    )
    await repo.replace_sprint_contract(
        session,
        sprint_id=sprint.id,
        criteria=[
            {"id": "c1", "description": "new", "status": "PASS", "evidence": "45 passed"},
            {"id": "c2", "description": "second", "status": "FAIL"},
        ],
    )
    await session.commit()

    rows = await repo.list_contracts(session, sprint.id)
    assert len(rows) == 2
    assert {r.description for r in rows} == {"new", "second"}


async def test_replace_sprint_contract_forces_fail_for_anything_not_pass(session: AsyncSession):
    """A typo'd or missing status must not become a silent PASS."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")

    await repo.replace_sprint_contract(
        session,
        sprint_id=sprint.id,
        criteria=[
            {"id": "c1", "description": "a", "status": "PASS"},
            {"id": "c2", "description": "b", "status": "pass"},  # wrong case
            {"id": "c3", "description": "c", "status": "weird"},
            {"id": "c4", "description": "d"},
        ],
    )
    await session.commit()

    by_description = {r.description: r.status for r in await repo.list_contracts(session, sprint.id)}
    assert by_description == {"a": "PASS", "b": "FAIL", "c": "FAIL", "d": "FAIL"}


async def test_replace_sprint_contract_keeps_the_full_criterion(session: AsyncSession):
    """`acceptance_criteria` keeps the structured criterion, not just the text."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")

    await repo.replace_sprint_contract(
        session,
        sprint_id=sprint.id,
        criteria=[{"id": "c1", "description": "a", "status": "PASS", "evidence": "done"}],
    )
    await session.commit()

    row = (await repo.list_contracts(session, sprint.id))[0]
    assert row.acceptance_criteria["id"] == "c1"
    # evidence is JSONB, so a plain string is wrapped rather than stored raw.
    assert row.evidence == {"text": "done"}


async def test_replace_sprint_contract_skips_non_dict_entries(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")

    await repo.replace_sprint_contract(
        session,
        sprint_id=sprint.id,
        criteria=["not a dict", {"id": "c1", "description": "ok"}],  # type: ignore[list-item]
    )
    await session.commit()

    assert len(await repo.list_contracts(session, sprint.id)) == 1


# ---------------------------------------------------------------------------
# evaluations and traces
# ---------------------------------------------------------------------------


async def test_save_and_list_evaluations(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")

    await repo.save_evaluation(
        session,
        task_id=task_id,
        sprint_id=sprint.id,
        verdict="FAIL",
        dimensions={"code_quality": 40.0},
        blocking_issues=[{"issue": "tests fail"}],
    )
    await repo.save_evaluation(session, task_id=task_id, sprint_id=sprint.id, verdict="PASS")

    await session.commit()

    evaluations = await repo.list_evaluations(session, task_id)
    assert [e.verdict for e in evaluations] == ["FAIL", "PASS"]
    assert evaluations[0].dimensions == {"code_quality": 40.0}
    assert evaluations[0].blocking_issues == [{"issue": "tests fail"}]
    # Never produced by the Evaluator yet — must stay NULL, not [].
    assert evaluations[0].non_blocking_issues is None


async def test_save_and_get_latest_trace(session: AsyncSession):
    from datetime import timedelta

    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")

    first = await repo.save_trace(
        session, task_id=task_id, trace_data={"timeline": [{"step": 1}], "summary": {}}, total_tokens=100
    )
    second = await repo.save_trace(
        session,
        task_id=task_id,
        trace_data={"timeline": [{"step": 1}, {"step": 2}], "summary": {"total_steps": 2}},
        total_tokens=250,
        total_duration_ms=88000,
        estimated_cost_cny=0.94,
    )
    # The two flushes land within the same stored timestamp tick (SQLite
    # truncates to seconds), so "latest" needs an explicit, unambiguous
    # ordering instead of depending on sub-second insert timing.
    second.created_at = first.created_at + timedelta(seconds=1)
    await session.commit()

    latest = await repo.get_latest_trace(session, task_id)
    assert latest is not None
    assert latest.total_tokens == 250
    assert latest.total_duration_ms == 88000
    assert latest.trace_data["summary"] == {"total_steps": 2}
    assert len(latest.trace_data["timeline"]) == 2


async def test_delete_task_records_removes_every_child_and_is_idempotent(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")
    sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")
    await repo.save_contract(session, sprint_id=sprint.id, description="c")
    await repo.save_evaluation(session, task_id=task_id, verdict="PASS", sprint_id=sprint.id)
    await repo.save_trace(session, task_id=task_id, trace_data={"summary": {}}, total_tokens=1)
    await repo.save_agent_eval_scores(session, task_id=task_id, faithfulness=0.5)
    other_id = uuid.uuid4()
    await repo.create_task(session, task_id=other_id, user_intent="keep")
    await session.commit()

    assert await repo.delete_task_records(session, task_id) is True
    await session.commit()

    assert await repo.get_task(session, task_id) is None
    assert await repo.list_sprints(session, task_id) == []
    assert await repo.list_contracts(session, sprint.id) == []
    assert await repo.list_evaluations(session, task_id) == []
    assert await repo.get_latest_trace(session, task_id) is None
    assert await repo.list_agent_eval_scores(session, task_id) == []
    # Other tasks are untouched, and deleting again is a clean no-op.
    assert await repo.get_task(session, other_id) is not None
    assert await repo.delete_task_records(session, task_id) is False
    await session.commit()


async def test_get_latest_trace_returns_none_when_absent(session: AsyncSession):
    assert await repo.get_latest_trace(session, uuid.uuid4()) is None


# ---------------------------------------------------------------------------
# agent eval scores
# ---------------------------------------------------------------------------


async def test_save_agent_eval_scores(session: AsyncSession):
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")

    await repo.save_agent_eval_scores(session, task_id=task_id, faithfulness=0.9, intent_satisfaction=1.0)
    await session.commit()

    rows = await repo.list_agent_eval_scores(session, task_id)
    assert len(rows) == 1
    assert rows[0].faithfulness == 0.9
    # Unset metrics stay NULL, so "not measured" is distinguishable from 0.0.
    assert rows[0].context_recall is None


async def test_save_agent_eval_scores_rejects_unknown_metric(session: AsyncSession):
    """A typo must raise, not write a row of all-NULLs that looks like "no data"."""
    task_id = uuid.uuid4()
    await repo.create_task(session, task_id=task_id, user_intent="x")

    with pytest.raises(ValueError, match="faitfulness"):
        await repo.save_agent_eval_scores(session, task_id=task_id, faitfulness=0.9)  # type: ignore[call-arg]
