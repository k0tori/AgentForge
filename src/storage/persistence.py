"""Non-blocking persistence facade for the PGE loop (design doc 12.1).

Persistence here is a **side channel**.  It must never be able to take the PGE
loop down: a database outage, a missing table, or schema drift has to degrade to
a log line rather than a failed task.  That policy lives in this module and
nowhere else — the repositories keep raising (so they stay honest and unit
testable), and the workflow graph never sees a database exception.

Enabled by ``settings.ENABLE_PERSISTENCE`` (default on; the integration tests
turn it off so they need no live PostgreSQL).

What gets written, and when:

======================  ==================================================
``task_started``        task row created (idempotent — the API and
                        ``run_task`` can both call it)
``plan_recorded``       one ``sprints`` row per planned Sprint
``evaluation_recorded`` the Sprint's status, its ``contracts`` rows, an
                        ``evaluations`` row, and — when the attempt retrieved
                        contexts — an ``agent_eval_scores`` row
``task_finished``       final task status + the whole ``traces`` row
======================  ==================================================
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.config import settings
from src.harness.evaluation.ragas import RAGASEvaluator
from src.storage import repositories as repo
from src.storage.database import async_session_factory

logger = logging.getLogger(__name__)

SessionFactory = async_sessionmaker[AsyncSession]

#: Terminal task statuses, i.e. the ones that also stamp ``completed_at``.
_TERMINAL_STATUSES = frozenset({"completed", "failed"})


def parse_task_id(raw: object) -> uuid.UUID | None:
    """Return ``raw`` as a UUID, or ``None`` when it is not one.

    ``AgentState["task_id"]`` is a plain string, and callers that never go
    through the API (unit tests, ad-hoc scripts) use readable ids like
    ``"e2e-test-001"``.  Those are not persistence failures, so they are skipped
    quietly instead of being logged as errors on every step.
    """
    if isinstance(raw, uuid.UUID):
        return raw
    if raw is None:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        return None


def _json_safe(value):
    """Best-effort conversion to JSON-serialisable data.

    ``trace_data`` goes into a JSONB column, and a single unserialisable value
    would lose the *entire* trace.  Unknown types are stringified instead.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(v) for v in value]
    return str(value)


def _sprint_goal(state: dict, sprint_number: int) -> str:
    """Look up the goal of ``sprint_number`` in the plan."""
    for step in state.get("plan") or []:
        if isinstance(step, dict) and step.get("id") == sprint_number:
            return str(step.get("description") or f"Sprint {sprint_number}")
    return f"Sprint {sprint_number}"


class PersistenceRecorder:
    """Writes PGE records to PostgreSQL without ever raising at the caller."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        session_factory: SessionFactory | None = None,
    ) -> None:
        # ``enabled=None`` means "follow settings", read on each step rather
        # than cached at construction — otherwise a test that flips
        # ENABLE_PERSISTENCE after import would still hit the database.
        self._enabled_override = enabled
        self._session_factory = session_factory or async_session_factory
        # A dead database must not produce one warning per step for the whole
        # run: the first failure of each step is reported, the rest are debug.
        self._reported: set[str] = set()

    @property
    def enabled(self) -> bool:
        if self._enabled_override is not None:
            return self._enabled_override
        return settings.ENABLE_PERSISTENCE

    async def _record(self, step: str, work: Callable[[AsyncSession], Awaitable[None]]) -> bool:
        """Run ``work`` in its own transaction; swallow and log any failure.

        Returns whether the write succeeded, so callers *can* care — but the
        return value is deliberately ignorable, and nothing in the main path
        depends on it.
        """
        if not self.enabled:
            return False
        try:
            async with self._session_factory() as session:
                await work(session)
                await session.commit()
            return True
        except Exception as exc:
            if step in self._reported:
                logger.debug("Persistence step %r still failing: %s", step, exc)
            else:
                self._reported.add(step)
                logger.warning(
                    "Persistence step %r failed and was skipped (non-fatal): %s",
                    step,
                    exc,
                )
            return False

    # -- task lifecycle ---------------------------------------------------

    async def task_started(
        self,
        *,
        task_id: object,
        intent: str,
        codebase_path: str | None = None,
        options: dict | None = None,
    ) -> bool:
        """Create the task row (idempotent)."""
        tid = parse_task_id(task_id)
        if tid is None:
            return False

        async def work(session: AsyncSession) -> None:
            await repo.ensure_task(
                session,
                task_id=tid,
                user_intent=intent,
                codebase_path=codebase_path,
                options=options,
            )

        return await self._record("task_started", work)

    async def task_status_changed(
        self,
        *,
        task_id: object,
        status: str,
        completed_at: datetime | None = None,
    ) -> bool:
        """Update a task's status from the API layer (dual-write)."""
        tid = parse_task_id(task_id)
        if tid is None:
            return False

        stamp = completed_at
        if stamp is None and status in _TERMINAL_STATUSES:
            stamp = datetime.now(UTC)

        async def work(session: AsyncSession) -> None:
            await repo.update_task_status(session, task_id=tid, status=status, completed_at=stamp)

        return await self._record("task_status_changed", work)

    # -- per-node hooks ---------------------------------------------------

    async def plan_recorded(self, state: dict) -> bool:
        """Upsert one ``sprints`` row per planned Sprint.

        Called after the ``plan`` node.  Upserting matters because a replan
        rewrites the plan (缺陷 16) — appending would leave orphaned rows from
        the discarded plan.
        """
        tid = parse_task_id(state.get("task_id"))
        if tid is None:
            return False

        steps = [s for s in (state.get("plan") or []) if isinstance(s, dict) and isinstance(s.get("id"), int)]
        if not steps:
            return False

        async def work(session: AsyncSession) -> None:
            for step in steps:
                await repo.save_sprint(
                    session,
                    task_id=tid,
                    sprint_number=step["id"],
                    goal=str(step.get("description") or f"Sprint {step['id']}"),
                )

        return await self._record("plan_recorded", work)

    async def evaluation_recorded(self, state: dict) -> bool:
        """Persist the Sprint status, its contract rows, and the evaluation.

        Called after the ``evaluate`` node, i.e. once per attempt — including
        retries, which is why the contract is written with
        :func:`repo.replace_sprint_contract` (delete + insert) rather than
        appended to.
        """
        tid = parse_task_id(state.get("task_id"))
        if tid is None:
            return False

        sprint_number = state.get("current_sprint", 1)
        criteria = [c for c in (state.get("sprint_contract") or []) if isinstance(c, dict)]
        retry_count = state.get("retry_count", 0)

        # "passed" only when there is at least one criterion and all of them
        # passed — an empty contract is not a success (same rule the router uses).
        all_pass = bool(criteria) and all(c.get("status") == "PASS" for c in criteria)
        sprint_status = "passed" if all_pass else "failed"
        verdict = state.get("final_verdict") or ("PASS" if all_pass else "FAIL")

        goal = _sprint_goal(state, sprint_number)
        dimensions = _json_safe(dict(state.get("dimension_scores") or {}))
        blocking = _json_safe(list(state.get("blocking_issues") or []))

        # RAGAS-style retrieval metrics, computed here in the side channel —
        # never in the Evaluator, which must not see retrieval contexts
        # (fresh-context isolation). No contexts -> no row: a missing metric
        # stays distinguishable from a zero score.
        contexts = [
            str(c) for c in (state.get("retrieval_contexts") or []) if str(c).strip()
        ]
        ragas_metrics: dict[str, float] | None = None
        if contexts:
            ragas_metrics = RAGASEvaluator().evaluate_all(
                question=goal,
                answer=str(state.get("code_diff") or ""),
                contexts=contexts,
            )

        async def work(session: AsyncSession) -> None:
            sprint = await repo.save_sprint(
                session,
                task_id=tid,
                sprint_number=sprint_number,
                goal=goal,
                status=sprint_status,
                retry_count=retry_count,
            )
            await repo.replace_sprint_contract(session, sprint_id=sprint.id, criteria=criteria)
            await repo.save_evaluation(
                session,
                task_id=tid,
                sprint_id=sprint.id,
                verdict=verdict,
                dimensions=dimensions,
                blocking_issues=blocking,
                # non_blocking_issues stays NULL: the Evaluator does not
                # distinguish them yet, and inventing an empty list would read
                # as "checked, none found".
            )
            if ragas_metrics is not None:
                await repo.save_agent_eval_scores(
                    session,
                    task_id=tid,
                    sprint_id=sprint.id,
                    **ragas_metrics,
                )

        return await self._record("evaluation_recorded", work)

    async def task_finished(self, state: dict, *, duration_ms: int | None = None) -> bool:
        """Write the final task status and the structured execution trace.

        The trace is what makes replay possible at all.  Note it is the
        **structured** trace (``TraceCollector.to_dict()``: a timeline of steps
        plus a summary), not the Generator's raw ``execution_trace`` log — the
        raw log has no notion of which agent acted, in which sprint, and replay
        needs exactly that.
        """
        tid = parse_task_id(state.get("task_id"))
        if tid is None:
            return False

        verdict = state.get("final_verdict")
        status = "completed" if verdict in ("PASS", "PASS_WITH_WARNINGS") else "failed"

        trace_data = _json_safe(state.get("structured_trace") or {})
        total = (state.get("cost_breakdown") or {}).get("total") or {}

        async def work(session: AsyncSession) -> None:
            await repo.update_task_status(
                session,
                task_id=tid,
                status=status,
                completed_at=datetime.now(UTC),
            )
            await repo.save_trace(
                session,
                task_id=tid,
                trace_data=trace_data,
                total_tokens=total.get("tokens"),
                total_duration_ms=duration_ms,
                estimated_cost_cny=total.get("estimated_cost_cny"),
            )

        return await self._record("task_finished", work)

    async def cleanup_expired_records(self, task_ids) -> int:
        """Delete side-channel records for the given expired task ids.

        The caller decides expiry (SQLite terminal time + retention — see
        ``TaskManager.expired_terminal_task_ids``); this only executes the
        deletion, reusing the same child-first order as task deletion.
        Returns how many PG task rows were actually removed. Like every
        other recorder method this never raises: a dead database means
        the records simply survive until a later sweep.
        """
        if not self.enabled:
            return 0
        ids: list[uuid.UUID] = []
        seen: set[uuid.UUID] = set()
        for raw in task_ids or []:
            parsed = parse_task_id(raw)
            if parsed is not None and parsed not in seen:
                seen.add(parsed)
                ids.append(parsed)
        if not ids:
            return 0
        try:
            async with self._session_factory() as session:
                removed = 0
                for tid in ids:
                    if await repo.delete_task_records(session, tid):
                        removed += 1
                await session.commit()
        except Exception:
            logger.warning("expired side-channel record cleanup failed", exc_info=True)
            return 0
        if removed:
            logger.info("Expired side-channel records removed for %d tasks", removed)
        return removed


#: Process-wide recorder used by the workflow graph and the API layer.
default_recorder = PersistenceRecorder()
