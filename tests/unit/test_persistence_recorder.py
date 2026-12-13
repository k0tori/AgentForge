"""Tests for the non-blocking persistence facade.

The property that matters most here is the negative one: **a database failure
must not reach the caller**.  Persistence is a side channel, and the PGE loop
has to keep running whether or not PostgreSQL is reachable.  Several of these
tests therefore assert on what does *not* happen.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from src.storage import repositories as repo
from src.storage.persistence import PersistenceRecorder, _json_safe, parse_task_id


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def recorder(factory) -> PersistenceRecorder:
    return PersistenceRecorder(enabled=True, session_factory=factory)


def _state(task_id: uuid.UUID, **overrides) -> dict:
    state = {
        "task_id": str(task_id),
        "plan": [{"id": 1, "description": "Tag model", "criteria": []}],
        "current_sprint": 1,
        "sprint_contract": [],
        "retry_count": 0,
        "final_verdict": None,
        "execution_trace": [],
        "cost_breakdown": {},
        "dimension_scores": {},
        "blocking_issues": [],
    }
    state.update(overrides)
    return state


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def test_parse_task_id_accepts_uuid_and_string():
    value = uuid.uuid4()
    assert parse_task_id(value) == value
    assert parse_task_id(str(value)) == value


@pytest.mark.parametrize("raw", ["e2e-test-001", "", None, 12345, object()])
def test_parse_task_id_rejects_non_uuid(raw):
    """Readable ids used by tests and scripts are skipped, not treated as errors."""
    assert parse_task_id(raw) is None


def test_json_safe_converts_unknown_types_instead_of_failing():
    class Opaque:
        def __str__(self) -> str:
            return "opaque"

    payload = {"a": [1, (2, 3)], "b": Opaque(), 4: {1: "x"}}
    assert _json_safe(payload) == {"a": [1, [2, 3]], "b": "opaque", "4": {"1": "x"}}


# ---------------------------------------------------------------------------
# the switch, and the failure policy
# ---------------------------------------------------------------------------


async def test_disabled_recorder_writes_nothing(factory):
    """ENABLE_PERSISTENCE=false must not even open a session."""
    opened = False
    original = factory

    def spy():
        nonlocal opened
        opened = True
        return original()

    recorder = PersistenceRecorder(enabled=False, session_factory=spy)  # type: ignore[arg-type]
    task_id = uuid.uuid4()

    assert await recorder.task_started(task_id=task_id, intent="x") is False
    assert await recorder.plan_recorded(_state(task_id)) is False
    assert await recorder.task_finished(_state(task_id)) is False
    assert opened is False


async def test_database_failure_is_swallowed_and_reported():
    """The whole point: a broken database returns False, it does not raise."""
    from sqlalchemy.exc import OperationalError

    def exploding_factory():
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    recorder = PersistenceRecorder(enabled=True, session_factory=exploding_factory)  # type: ignore[arg-type]
    task_id = uuid.uuid4()

    assert await recorder.task_started(task_id=task_id, intent="x") is False
    assert await recorder.plan_recorded(_state(task_id)) is False
    assert await recorder.evaluation_recorded(_state(task_id)) is False
    assert await recorder.task_finished(_state(task_id)) is False


async def test_recorder_skips_states_with_unusable_task_id(recorder, factory):
    """A non-UUID task id is skipped quietly — not logged as a database error."""
    assert await recorder.task_started(task_id="e2e-test-001", intent="x") is False
    assert await recorder.plan_recorded(_state("e2e-test-001")) is False

    async with factory() as session:
        assert await repo.list_sprints(session, uuid.uuid4()) == []


async def test_repeated_failures_are_only_reported_once(caplog):
    """A dead database must not produce one warning per step for a 15-minute run."""
    import logging

    def exploding_factory():
        raise RuntimeError("down")

    recorder = PersistenceRecorder(enabled=True, session_factory=exploding_factory)  # type: ignore[arg-type]
    task_id = uuid.uuid4()

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await recorder.plan_recorded(_state(task_id))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------
# the writes
# ---------------------------------------------------------------------------


async def test_task_started_then_status_changed(recorder, factory):
    task_id = uuid.uuid4()

    assert await recorder.task_started(task_id=task_id, intent="add Tag", codebase_path="/tmp/toy") is True
    # Idempotent: run_task calls this again after the API already did.
    assert await recorder.task_started(task_id=task_id, intent="add Tag", codebase_path="/tmp/toy") is True

    assert await recorder.task_status_changed(task_id=task_id, status="running") is True

    async with factory() as session:
        task = await repo.get_task(session, task_id)
        assert task is not None
        assert task.user_intent == "add Tag"
        assert task.status == "running"
        assert task.completed_at is None


async def test_task_status_changed_stamps_terminal_status(recorder, factory):
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")
    await recorder.task_status_changed(task_id=task_id, status="failed")

    async with factory() as session:
        task = await repo.get_task(session, task_id)
        assert task.completed_at is not None


async def test_plan_recorded_creates_one_sprint_per_step(recorder, factory):
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    state = _state(
        task_id,
        plan=[
            {"id": 1, "description": "Tag model", "criteria": []},
            {"id": 2, "description": "Link table", "criteria": []},
            {"id": 3, "description": "Routes", "criteria": []},
        ],
    )
    assert await recorder.plan_recorded(state) is True

    async with factory() as session:
        sprints = await repo.list_sprints(session, task_id)
        assert [(s.sprint_number, s.goal) for s in sprints] == [
            (1, "Tag model"),
            (2, "Link table"),
            (3, "Routes"),
        ]


async def test_plan_recorded_ignores_empty_plan(recorder):
    """Nothing to record is not a failure, but it is also not a write."""
    assert await recorder.plan_recorded(_state(uuid.uuid4(), plan=[])) is False


async def test_evaluation_recorded_writes_sprint_contract_and_evaluation(recorder, factory):
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    state = _state(
        task_id,
        sprint_contract=[
            {"id": "c1", "description": "model exists", "status": "PASS", "evidence": "file written"},
            {"id": "c2", "description": "tests pass", "status": "FAIL", "evidence": "1 passed / 33 failed"},
        ],
        retry_count=2,
        final_verdict="FAIL",
        dimension_scores={"code_quality": 40.0},
        blocking_issues=[{"issue": "tests fail"}],
    )
    assert await recorder.evaluation_recorded(state) is True

    async with factory() as session:
        sprint = await repo.get_sprint(session, task_id=task_id, sprint_number=1)
        assert sprint is not None
        assert sprint.status == "failed"
        assert sprint.retry_count == 2
        assert sprint.goal == "Tag model"

        contracts = await repo.list_contracts(session, sprint.id)
        assert {c.description: c.status for c in contracts} == {
            "model exists": "PASS",
            "tests pass": "FAIL",
        }

        evaluations = await repo.list_evaluations(session, task_id)
        assert len(evaluations) == 1
        assert evaluations[0].verdict == "FAIL"
        assert evaluations[0].dimensions == {"code_quality": 40.0}
        assert evaluations[0].blocking_issues == [{"issue": "tests fail"}]


async def test_evaluation_recorded_marks_sprint_passed_only_when_all_pass(recorder, factory):
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    await recorder.evaluation_recorded(
        _state(
            task_id,
            sprint_contract=[
                {"id": "c1", "description": "a", "status": "PASS"},
                {"id": "c2", "description": "b", "status": "PASS"},
            ],
            final_verdict="PASS",
        )
    )

    async with factory() as session:
        sprint = await repo.get_sprint(session, task_id=task_id, sprint_number=1)
        assert sprint.status == "passed"


async def test_evaluation_recorded_treats_an_empty_contract_as_not_passed(recorder, factory):
    """Same rule the router uses: all([]) is True, so "no criteria" must not pass.

    This is the storage-layer twin of the empty-contract hole that let a run
    route straight to ``end`` and merge whatever it had produced.
    """
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    await recorder.evaluation_recorded(_state(task_id, sprint_contract=[]))

    async with factory() as session:
        sprint = await repo.get_sprint(session, task_id=task_id, sprint_number=1)
        assert sprint.status == "failed"


async def test_evaluation_recorded_replaces_previous_attempt(recorder, factory):
    """Retries re-evaluate the same sprint; the contract must not accumulate."""
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    await recorder.evaluation_recorded(
        _state(task_id, sprint_contract=[{"id": "c1", "description": "old", "status": "FAIL"}])
    )
    await recorder.evaluation_recorded(
        _state(task_id, sprint_contract=[{"id": "c1", "description": "new", "status": "PASS"}])
    )

    async with factory() as session:
        sprint = await repo.get_sprint(session, task_id=task_id, sprint_number=1)
        contracts = await repo.list_contracts(session, sprint.id)
        assert [c.description for c in contracts] == ["new"]
        # ...but both evaluations are kept: the history of attempts is evidence.
        assert len(await repo.list_evaluations(session, task_id)) == 2


async def test_task_finished_writes_status_and_trace(recorder, factory):
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    state = _state(
        task_id,
        final_verdict="PASS",
        structured_trace={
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
        cost_breakdown={"total": {"tokens": 849622, "estimated_cost_cny": 0.9437}},
    )
    assert await recorder.task_finished(state, duration_ms=428_000) is True

    async with factory() as session:
        task = await repo.get_task(session, task_id)
        assert task.status == "completed"
        assert task.completed_at is not None

        trace = await repo.get_latest_trace(session, task_id)
        assert trace is not None
        assert trace.total_tokens == 849622
        assert trace.total_duration_ms == 428_000
        assert trace.estimated_cost_cny == 0.9437
        # The *structured* trace is what gets persisted — a timeline plus a
        # summary, not the Generator's raw per-call log.
        assert trace.trace_data["trace_id"] == "t-1"
        assert trace.trace_data["summary"]["final_verdict"] == "PASS"
        assert trace.trace_data["timeline"][0]["tool_calls"][0]["tool"] == "write_file"


async def test_task_finished_stores_an_empty_document_when_there_is_no_trace(recorder, factory):
    """A run with no structured trace still writes a well-formed document.

    ``traces.trace_data`` is NOT NULL, and a missing trace must look like an
    empty trace rather than like a corrupt row.
    """
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")
    await recorder.task_finished(_state(task_id, final_verdict="FAIL"))

    async with factory() as session:
        trace = await repo.get_latest_trace(session, task_id)
        assert trace is not None
        assert trace.trace_data == {}


@pytest.mark.parametrize(
    ("verdict", "expected"),
    [("PASS", "completed"), ("PASS_WITH_WARNINGS", "completed"), ("FAIL", "failed"), (None, "failed")],
)
async def test_task_finished_maps_verdict_to_status(recorder, factory, verdict, expected):
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")
    await recorder.task_finished(_state(task_id, final_verdict=verdict))

    async with factory() as session:
        task = await repo.get_task(session, task_id)
        assert task.status == expected


async def test_task_finished_serialises_an_awkward_trace_instead_of_losing_it(recorder, factory):
    """One unserialisable value must not cost the entire trace."""
    task_id = uuid.uuid4()
    await recorder.task_started(task_id=task_id, intent="x")

    class Opaque:
        def __str__(self) -> str:
            return "opaque-arg"

    await recorder.task_finished(
        _state(
            task_id,
            final_verdict="FAIL",
            structured_trace={"timeline": [{"step": 1, "agent": "generator", "args": Opaque()}]},
        )
    )

    async with factory() as session:
        trace = await repo.get_latest_trace(session, task_id)
        assert trace is not None
        assert trace.trace_data["timeline"][0]["args"] == "opaque-arg"


# ---------------------------------------------------------------------------
# expired side-channel record cleanup (M22)
# ---------------------------------------------------------------------------


async def _seed_side_channel(factory, task_id: uuid.UUID) -> None:
    async with factory() as session:
        await repo.ensure_task(session, task_id=task_id, user_intent="x")
        sprint = await repo.save_sprint(session, task_id=task_id, sprint_number=1, goal="g")
        await repo.save_evaluation(session, task_id=task_id, verdict="PASS", sprint_id=sprint.id)
        await repo.save_trace(session, task_id=task_id, trace_data={"summary": {}}, total_tokens=7)
        await session.commit()


async def test_cleanup_expired_records_deletes_only_the_given_tasks(recorder, factory):
    expired_id = uuid.uuid4()
    kept_id = uuid.uuid4()
    await _seed_side_channel(factory, expired_id)
    await _seed_side_channel(factory, kept_id)

    removed = await recorder.cleanup_expired_records([expired_id, uuid.uuid4()])
    assert removed == 1

    async with factory() as session:
        assert await repo.get_task(session, expired_id) is None
        assert await repo.list_sprints(session, expired_id) == []
        assert await repo.list_evaluations(session, expired_id) == []
        assert await repo.get_latest_trace(session, expired_id) is None
        assert await repo.get_task(session, kept_id) is not None
        assert await repo.get_latest_trace(session, kept_id) is not None

    # Idempotent: the rows are already gone, so nothing more is removed.
    assert await recorder.cleanup_expired_records([expired_id]) == 0


async def test_cleanup_expired_records_disabled_keeps_everything(factory):
    recorder = PersistenceRecorder(enabled=False, session_factory=factory)
    task_id = uuid.uuid4()
    await _seed_side_channel(factory, task_id)

    assert await recorder.cleanup_expired_records([task_id]) == 0
    async with factory() as session:
        assert await repo.get_task(session, task_id) is not None


async def test_cleanup_expired_records_swallows_database_failure():
    """A dead database must not propagate — expiry is housekeeping, not work."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    recorder = PersistenceRecorder(enabled=True, session_factory=factory)
    try:
        assert await recorder.cleanup_expired_records([uuid.uuid4()]) == 0
    finally:
        await engine.dispose()
