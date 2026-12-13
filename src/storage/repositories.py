"""Repository layer: plain async CRUD over the tables in :mod:`src.storage.models`.

Design notes
------------
*Every* function takes an ``AsyncSession`` explicitly — there is no module-level
session and no hidden engine.  Two reasons:

1. It keeps this layer testable against an in-memory SQLite database
   (``tests/unit/test_storage_repositories.py``) with no live PostgreSQL.
2. It keeps the *policy* about database failures out of here.  These functions
   raise; deciding that a failure is survivable is the caller's job.  The
   non-blocking wrapper that the PGE loop actually uses is
   :mod:`src.storage.persistence`.

Functions flush but do not commit: the transaction boundary belongs to whoever
opened the session.
"""

from __future__ import annotations

import uuid

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col

from src.storage.models import (
    AgentEvalScore,
    Contract,
    Evaluation,
    Sprint,
    Task,
    Trace,
)


async def _all(session: AsyncSession, statement) -> list:
    """Run a SELECT and return its scalar rows.

    Deliberately the plain SQLAlchemy API rather than SQLModel's
    ``session.exec``: ``src/storage/database.py`` hands out SQLAlchemy's
    ``AsyncSession``, which has no ``exec``.  Staying on the common API means
    this module works with either session class.
    """
    result = await session.execute(statement)
    return list(result.scalars().all())


async def _first(session: AsyncSession, statement):
    """Run a SELECT and return the first scalar row, or ``None``."""
    rows = await _all(session, statement)
    return rows[0] if rows else None

# ---------------------------------------------------------------------------
# tasks
# ---------------------------------------------------------------------------


async def create_task(
    session: AsyncSession,
    *,
    user_intent: str,
    task_id: uuid.UUID | None = None,
    codebase_path: str | None = None,
    options: dict | None = None,
) -> Task:
    """Insert a ``tasks`` row.

    ``task_id`` may be supplied so the row shares the id the caller already put
    into ``AgentState``; otherwise one is generated.
    """
    task = Task(
        id=task_id or uuid.uuid4(),
        user_intent=user_intent,
        status="pending",
        codebase_path=codebase_path,
        options=options,
    )
    session.add(task)
    await session.flush()
    return task


async def ensure_task(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    user_intent: str,
    codebase_path: str | None = None,
    options: dict | None = None,
) -> Task:
    """Fetch the task row, creating it when absent.

    Idempotent by design.  Two callers legitimately create the same task: the
    API layer when a request is accepted, and ``run_task`` when it is invoked
    directly (the CLI and ``scripts/run_demo.py`` never go through the API).
    A plain insert would blow up with a primary-key violation on the second one.
    """
    existing = await session.get(Task, task_id)
    if existing is not None:
        return existing
    return await create_task(
        session,
        task_id=task_id,
        user_intent=user_intent,
        codebase_path=codebase_path,
        options=options,
    )


async def update_task_status(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    status: str,
    completed_at=None,
) -> Task | None:
    """Update a task's status (and optionally its completion time).

    Returns ``None`` when the task row does not exist — the caller may be
    running with persistence that started late, which is not an error.
    """
    task = await session.get(Task, task_id)
    if task is None:
        return None
    task.status = status
    if completed_at is not None:
        task.completed_at = completed_at
    session.add(task)
    await session.flush()
    return task


async def get_task(session: AsyncSession, task_id: uuid.UUID) -> Task | None:
    """Fetch a task by id."""
    return await session.get(Task, task_id)


async def delete_task_records(session: AsyncSession, task_id: uuid.UUID) -> bool:
    """Delete a task and every side-channel row that references it.

    Children first (``contracts`` hang off ``sprints``; the rest carry the
    task id directly), then the sprint rows, then the task row itself.
    Returns True when a task row existed. Idempotent: deleting an absent
    task deletes nothing and returns False. Flushes but does not commit —
    the caller owns the transaction, so a failure mid-delete rolls the
    whole thing back.
    """
    sprint_ids = [sprint.id for sprint in await list_sprints(session, task_id)]
    for sprint_id in sprint_ids:
        await session.execute(delete(Contract).where(col(Contract.sprint_id) == sprint_id))
    for model in (Evaluation, AgentEvalScore, Trace):
        await session.execute(delete(model).where(col(model.task_id) == task_id))
    await session.execute(delete(Sprint).where(col(Sprint.task_id) == task_id))
    result = await session.execute(delete(Task).where(col(Task.id) == task_id))
    await session.flush()
    return (result.rowcount or 0) == 1


# ---------------------------------------------------------------------------
# sprints
# ---------------------------------------------------------------------------


async def save_sprint(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    sprint_number: int,
    goal: str,
    status: str = "pending",
    retry_count: int = 0,
) -> Sprint:
    """Upsert a Sprint row keyed on ``(task_id, sprint_number)``.

    Upsert rather than insert because a replan legitimately re-runs the same
    sprint number (缺陷 16) — appending would grow a new row on every attempt
    and make "how many retries did sprint 2 need" unanswerable.
    """
    existing = await _first(
        session,
        select(Sprint).where(
            col(Sprint.task_id) == task_id,
            col(Sprint.sprint_number) == sprint_number,
        ),
    )

    if existing is not None:
        existing.goal = goal
        existing.status = status
        existing.retry_count = retry_count
        session.add(existing)
        await session.flush()
        return existing

    sprint = Sprint(
        task_id=task_id,
        sprint_number=sprint_number,
        goal=goal,
        status=status,
        retry_count=retry_count,
    )
    session.add(sprint)
    await session.flush()
    return sprint


async def get_sprint(session: AsyncSession, *, task_id: uuid.UUID, sprint_number: int) -> Sprint | None:
    """Fetch one Sprint by task + number."""
    return await _first(
        session,
        select(Sprint).where(
            col(Sprint.task_id) == task_id,
            col(Sprint.sprint_number) == sprint_number,
        ),
    )


async def list_sprints(session: AsyncSession, task_id: uuid.UUID) -> list[Sprint]:
    """All Sprints of a task, in order."""
    return await _all(
        session,
        select(Sprint).where(col(Sprint.task_id) == task_id).order_by(col(Sprint.sprint_number)),
    )


# ---------------------------------------------------------------------------
# contracts
# ---------------------------------------------------------------------------


async def save_contract(
    session: AsyncSession,
    *,
    sprint_id: uuid.UUID,
    description: str,
    acceptance_criteria: dict | None = None,
    status: str = "FAIL",
    evidence: dict | None = None,
) -> Contract:
    """Append a single contract row (one row per acceptance criterion).

    ``status`` defaults to ``"FAIL"`` to mirror the Default-FAIL invariant at
    the storage layer.  For writing a whole sprint's contract idempotently use
    :func:`replace_sprint_contract` instead.
    """
    contract = Contract(
        sprint_id=sprint_id,
        description=description,
        acceptance_criteria=acceptance_criteria or {},
        status=status,
        evidence=evidence,
    )
    session.add(contract)
    await session.flush()
    return contract


async def replace_sprint_contract(
    session: AsyncSession,
    *,
    sprint_id: uuid.UUID,
    criteria: list[dict],
) -> list[Contract]:
    """Replace a sprint's contract rows with ``criteria``.

    Delete-then-insert, so re-evaluating the same sprint (a retry, or a replan
    that lands on the same number) does not pile up stale rows.  Each item is
    expected to look like ``{"id": ..., "description": ..., "status": ...,
    "evidence": ...}`` — the same shape as ``AgentState["sprint_contract"]``.
    """
    await session.execute(delete(Contract).where(col(Contract.sprint_id) == sprint_id))

    rows: list[Contract] = []
    for criterion in criteria:
        if not isinstance(criterion, dict):
            continue
        rows.append(
            Contract(
                sprint_id=sprint_id,
                description=str(criterion.get("description") or criterion.get("id") or "criterion"),
                acceptance_criteria=dict(criterion),
                # Never trust the caller to have set this: anything that is not
                # an explicit PASS is a FAIL.
                status="PASS" if criterion.get("status") == "PASS" else "FAIL",
                evidence=_as_json_object(criterion.get("evidence")),
            )
        )

    session.add_all(rows)
    await session.flush()
    return rows


async def list_contracts(session: AsyncSession, sprint_id: uuid.UUID) -> list[Contract]:
    """All contract rows of a sprint."""
    return await _all(session, select(Contract).where(col(Contract.sprint_id) == sprint_id))


def _as_json_object(value: object) -> dict | None:
    """Coerce evidence into something a JSONB column accepts.

    ``Criterion.evidence`` is a plain string in the domain model, but the column
    is ``JSONB``.  Wrapping it keeps the column type honest instead of letting a
    bare string through and producing a JSON scalar.
    """
    if value is None or value == "":
        return None
    if isinstance(value, dict):
        return value
    return {"text": str(value)}


# ---------------------------------------------------------------------------
# evaluations
# ---------------------------------------------------------------------------


async def save_evaluation(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    verdict: str,
    sprint_id: uuid.UUID | None = None,
    overall_score: float | None = None,
    dimensions: dict | None = None,
    blocking_issues: list | None = None,
    non_blocking_issues: list | None = None,
) -> Evaluation:
    """Append an Evaluator report."""
    evaluation = Evaluation(
        task_id=task_id,
        sprint_id=sprint_id,
        verdict=verdict,
        overall_score=overall_score,
        dimensions=dimensions or {},
        blocking_issues=blocking_issues,
        non_blocking_issues=non_blocking_issues,
    )
    session.add(evaluation)
    await session.flush()
    return evaluation


async def list_evaluations(session: AsyncSession, task_id: uuid.UUID) -> list[Evaluation]:
    """All evaluations of a task, oldest first."""
    return await _all(
        session,
        select(Evaluation).where(col(Evaluation.task_id) == task_id).order_by(col(Evaluation.created_at)),
    )


# ---------------------------------------------------------------------------
# traces
# ---------------------------------------------------------------------------


async def save_trace(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    trace_data: dict,
    total_tokens: int | None = None,
    total_duration_ms: int | None = None,
    estimated_cost_cny: float | None = None,
) -> Trace:
    """Append the structured execution trace of a task."""
    trace = Trace(
        task_id=task_id,
        trace_data=trace_data,
        total_tokens=total_tokens,
        total_duration_ms=total_duration_ms,
        estimated_cost_cny=estimated_cost_cny,
    )
    session.add(trace)
    await session.flush()
    return trace


async def get_latest_trace(session: AsyncSession, task_id: uuid.UUID) -> Trace | None:
    """Most recent trace of a task, or ``None``."""
    return await _first(
        session,
        select(Trace).where(col(Trace.task_id) == task_id).order_by(col(Trace.created_at).desc()),
    )


# ---------------------------------------------------------------------------
# agent_eval_scores
# ---------------------------------------------------------------------------

#: Metrics accepted by :func:`save_agent_eval_scores`.  Anything else raises,
#: so a typo in a metric name cannot silently write nothing.
AGENT_EVAL_METRICS: tuple[str, ...] = (
    "faithfulness",
    "answer_relevancy",
    "context_precision",
    "context_recall",
    "tool_call_accuracy",
    "task_completion_rate",
    "step_reasonableness",
    "intent_satisfaction",
)


async def save_agent_eval_scores(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    sprint_id: uuid.UUID | None = None,
    **metrics: float | None,
) -> AgentEvalScore:
    """Append a row of agent/RAGAS metrics.

    Only names in :data:`AGENT_EVAL_METRICS` are accepted.  A typo would
    otherwise be swallowed and produce a row of all-NULLs that looks like
    "no metrics collected" rather than "you misspelled the column".
    """
    unknown = set(metrics) - set(AGENT_EVAL_METRICS)
    if unknown:
        raise ValueError(f"Unknown agent eval metric(s): {sorted(unknown)}")

    row = AgentEvalScore(task_id=task_id, sprint_id=sprint_id, **metrics)
    session.add(row)
    await session.flush()
    return row


async def list_agent_eval_scores(session: AsyncSession, task_id: uuid.UUID) -> list[AgentEvalScore]:
    """All agent eval rows of a task."""
    return await _all(session, select(AgentEvalScore).where(col(AgentEvalScore.task_id) == task_id))
