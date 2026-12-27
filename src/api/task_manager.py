"""Task manager for tracking task execution.

Durable rows live in SQLite. Live SSE subscribers read the same event history.
In-memory TTL cleanup applies when no database is bound.
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field

from src.config import settings

logger = logging.getLogger(__name__)


class WorkerBusyError(RuntimeError):
    """Another live process already owns the task database."""


class TaskNotDeletableError(RuntimeError):
    """Only terminal tasks may be deleted; cancel a running task first."""

    def __init__(self, status: str) -> None:
        super().__init__(f"task is {status}; only terminal tasks can be deleted")
        self.status = status


class TaskDeletionError(RuntimeError):
    """The task's local artifacts could not be removed; the row was kept."""


class IdempotencyConflictError(RuntimeError):
    """The idempotency key exists and the request body does not match."""

    def __init__(self, task_id: str) -> None:
        super().__init__(f"idempotency key already belongs to task {task_id}")
        self.task_id = task_id


class TaskStatus(StrEnum):
    """Task execution status."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


class TaskEvent(BaseModel):
    """SSE event for task progress."""

    event: str
    data: dict[str, Any]
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TaskState(BaseModel):
    """Full task state."""

    task_id: uuid.UUID
    status: TaskStatus = TaskStatus.PENDING
    intent: str = ""
    codebase_path: str = "./toy-repo"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    events: list[TaskEvent] = Field(default_factory=list)
    idempotency_key: str | None = None
    request_hash: str | None = None
    #: Original request options (executor/change/...), kept so a terminal
    #: task can be retried faithfully instead of guessing the executor.
    options: dict[str, Any] | None = None


_TERMINAL = frozenset({
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.INTERRUPTED,
    TaskStatus.CANCELLED,
})


def _is_terminal(status: TaskStatus) -> bool:
    return status in _TERMINAL


_BUNDLE_FILE = re.compile(
    r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(\.origin)?\.bundle$"
)


class TaskManager:
    """Manages task execution and state with TTL-based cleanup."""

    # Tasks completed before this duration are eligible for cleanup
    CLEANUP_THRESHOLD = timedelta(hours=1)

    def __init__(self) -> None:
        self._tasks: dict[uuid.UUID, TaskState] = {}
        self._listeners: dict[uuid.UUID, set[asyncio.Event]] = {}
        self._store = None
        self._started: set[uuid.UUID] = set()
        self._owner = True

    @property
    def database_path(self) -> str | None:
        """Path of the bound task database. Bundles are stored beside this file."""
        store = self._store
        if store is None:
            return None
        return store.path

    def use_memory(self) -> None:
        """Drop the persistent store and the in-memory cache. Used by tests."""
        if self._store is not None:
            self._store.close()
            self._store = None
        self._tasks.clear()
        for task_id in list(self._listeners):
            self._notify(task_id)
        self._listeners.clear()
        self._started = set()
        self._owner = True

    def bind(self, path: str, *, owner: bool = True) -> int:
        """Open the task database.

        The owner is the only process that may execute tasks. It takes an
        exclusive flock. A dead owner's lock is released by the kernel, so the
        next owner marks that process's pending and running rows interrupted.
        A second live process must pass owner=False to read. It does not
        interrupt anything and it cannot execute.
        """
        from src.api.task_store import SqliteTaskStore

        self.use_memory()
        store = SqliteTaskStore(path)
        if owner and not store.acquire_owner():
            store.close()
            raise WorkerBusyError(path)
        self._store = store
        self._owner = owner
        if not owner:
            return 0
        try:
            for task in store.load_active():
                self._tasks[task.task_id] = task
            return self.mark_interrupted()
        except Exception:
            self.use_memory()
            raise

    def mark_interrupted(self) -> int:
        """Fail closed on tasks that were still executing when the previous owner stopped."""
        from src.harness.workspace import published_branch_name

        self._require_owner()
        count = 0
        for task in list(self._tasks.values()):
            if task.status not in (TaskStatus.PENDING, TaskStatus.RUNNING):
                continue
            expected = published_branch_name(str(task.task_id))
            recorded_name = str((task.result or {}).get("result_branch") or "").strip()
            recorded = recorded_name or expected
            task.status = TaskStatus.INTERRUPTED
            task.error = (
                "Process restarted while this task was in progress. "
                "It was not resumed and did not succeed. "
                f"Branch {recorded} is not an accepted result."
            )
            task.completed_at = datetime.now(UTC)
            task.events.append(TaskEvent(event="interrupted", data={"status": TaskStatus.INTERRUPTED.value}))
            self._persist(task)
            self._settle_intake(task)
            count += 1
        return count

    def _require_owner(self) -> None:
        if self._store is not None and not self._owner:
            raise WorkerBusyError("this process is not the task database owner")

    def require_owner(self) -> None:
        """Public owner check, for routes that must refuse before doing
        any side-channel work (deletion) they cannot take back."""
        self._require_owner()

    def _persist(self, task: TaskState) -> None:
        if self._store is not None:
            self._store.upsert(task)
        if _is_terminal(task.status):
            # Once SQLite owns the final snapshot, only active streams need
            # to hold it. Keep memory-only results until their normal TTL.
            self._started.discard(task.task_id)
            if self._store is not None:
                self._tasks.pop(task.task_id, None)
            self._notify(task.task_id)

    def _notify(self, task_id: uuid.UUID) -> None:
        for listener in self._listeners.get(task_id, ()):
            listener.set()

    def _forget(self, task_id: uuid.UUID) -> None:
        self._tasks.pop(task_id, None)
        self._started.discard(task_id)
        self._notify(task_id)

    def cleanup_old_tasks(self) -> int:
        """Remove tasks completed more than CLEANUP_THRESHOLD ago.

        Persisted terminal tasks are already evicted. Their rows remain
        available for GET, retry, idempotency checks, and stream replay.

        Returns:
            Number of tasks removed
        """
        if self._store is not None:
            return 0
        now = datetime.now(UTC)
        to_remove = []

        for task_id, task in self._tasks.items():
            if _is_terminal(task.status):
                if task.completed_at and (now - task.completed_at) > self.CLEANUP_THRESHOLD:
                    to_remove.append(task_id)

        for task_id in to_remove:
            self._forget(task_id)

        if to_remove:
            logger.info("Cleaned up %d old tasks", len(to_remove))

        return len(to_remove)

    def cleanup_expired_bundles(
        self,
        *,
        now: datetime | None = None,
        retention_days: float | None = None,
        max_total_bytes: int | None = None,
        max_file_bytes: int | None = None,
    ) -> dict[str, int]:
        """Sweep result/origin bundles that are expired, unreachable, or over quota.

        Three removal verdicts, in this order:

        * **orphan** — no task row exists for its id. Nobody can serve it
          (bundle download and retry both go through the row), so it is
          dead weight regardless of age;
        * **expired** — its task is terminal, its ``completed_at`` is
          older than the retention window, and retention is enabled
          (``RESULT_BUNDLE_RETENTION_DAYS`` > 0; 0 keeps terminal bundles
          indefinitely, since a bundle may be the only copy of a result);
        * **oversized** — a single file larger than
          ``RESULT_BUNDLE_MAX_FILE_BYTES`` (> 0) belonging to a terminal
          task. This one is per *file*, unlike quota's per-task eviction:
          the cap is a bound on one file, so only that file goes (a large
          result bundle falls, a small origin bundle of the same task
          stays). Pending/running files are exempt — a snapshot taken
          before the cap was lowered is not yanked mid-run;
        * **quota** — after the first two passes, if the remaining bundle
          files still exceed ``RESULT_BUNDLE_MAX_TOTAL_BYTES`` (> 0), whole
          tasks are evicted oldest-terminal-first until the total fits.
          Eviction is per task: a task's result and origin bundles go
          together, never half — a half-evicted task would look kept but
          fail retry. Ties on terminal time break by task id. This phase
          is independent of the retention window.

        Running/pending tasks are never swept by any phase (an origin
        bundle exists from creation, before any terminal time exists); if
        protected files alone exceed the quota, the excess is logged and
        left in place. Foreign files in the results directory are ignored
        and do not count toward the quota. In memory mode (no bound
        store) and in a non-owner reader this is a no-op: there is no
        durable catalogue to judge orphans against. Per-file failures are
        counted and logged, never raised — a sweep must not break task
        creation or startup. Returns per-category file counts.
        """
        from src.intake_lifecycle import results_directory

        stats = {"expired": 0, "orphans": 0, "oversized": 0, "kept": 0, "quota": 0, "failed": 0}
        if self._store is None or not self._owner:
            return stats
        if retention_days is None:
            retention_days = float(settings.RESULT_BUNDLE_RETENTION_DAYS or 0)
        retention = timedelta(days=max(0.0, float(retention_days)))
        if max_total_bytes is None:
            max_total_bytes = int(settings.RESULT_BUNDLE_MAX_TOTAL_BYTES or 0)
        quota_cap = max(0, int(max_total_bytes))
        if max_file_bytes is None:
            max_file_bytes = int(settings.RESULT_BUNDLE_MAX_FILE_BYTES or 0)
        file_cap = max(0, int(max_file_bytes))
        moment = now or datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        results = results_directory(self.database_path)
        if results is None:
            logger.warning("Bundle sweep skipped: results directory is not available")
            return stats
        try:
            entries = list(results.iterdir())
        except OSError:
            logger.warning("Bundle sweep skipped: cannot list %s", results)
            return stats

        terminal_values = {status.value for status in _TERMINAL}
        lifecycle: dict[str, tuple[str, str | None] | None] = {}
        # (task_id, terminal time or None when protected, path, size)
        kept_files: list[tuple[str, datetime | None, Any, int]] = []
        for entry in entries:
            match = _BUNDLE_FILE.match(entry.name)
            if match is None:
                continue
            task_id = match.group(1)
            if task_id not in lifecycle:
                lifecycle[task_id] = self._store.task_lifecycle(task_id)
            try:
                size = entry.stat().st_size
            except OSError:
                size = 0
            row = lifecycle[task_id]
            if row is None:
                verdict = "orphans"
                finished = None
            else:
                verdict = "kept"
                status, completed_at = row
                finished = None
                if status in terminal_values and completed_at:
                    try:
                        parsed = datetime.fromisoformat(completed_at)
                    except ValueError:
                        parsed = None
                    if parsed is not None:
                        finished = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
                if retention and finished is not None and moment - finished > retention:
                    verdict = "expired"
                elif file_cap and status in terminal_values and size > file_cap:
                    verdict = "oversized"
            if verdict == "kept":
                stats["kept"] += 1
                kept_files.append((task_id, finished, entry, size))
                continue
            try:
                entry.unlink()
            except OSError:
                logger.warning("Bundle sweep could not remove %s", entry.name)
                stats["failed"] += 1
                continue
            stats[verdict] += 1

        if quota_cap > 0 and kept_files:
            total = sum(size for _tid, _fin, _entry, size in kept_files)
            if total > quota_cap:
                by_task: dict[str, tuple[datetime, list[tuple[Any, int]]]] = {}
                for tid, fin, entry, size in kept_files:
                    if fin is None:
                        continue
                    by_task.setdefault(tid, (fin, []))[1].append((entry, size))
                for tid in sorted(by_task, key=lambda t: (by_task[t][0], t)):
                    if total <= quota_cap:
                        break
                    for entry, size in by_task[tid][1]:
                        try:
                            entry.unlink()
                        except OSError:
                            logger.warning("Bundle sweep could not remove %s", entry.name)
                            stats["failed"] += 1
                            continue
                        stats["quota"] += 1
                        stats["kept"] -= 1
                        total -= size
                if total > quota_cap:
                    logger.warning(
                        "Bundle quota of %s bytes cannot be met: %s bytes belong to "
                        "pending/running tasks and are never evicted",
                        quota_cap, total,
                    )
        if stats["expired"] or stats["orphans"] or stats["oversized"] or stats["quota"] or stats["failed"]:
            logger.info("Bundle sweep: %s", stats)
        return stats

    def expired_terminal_task_ids(
        self,
        *,
        now: datetime | None = None,
        retention_days: float | None = None,
    ) -> list[uuid.UUID]:
        """Terminal tasks whose retention window has passed, by SQLite time.

        The SQLite row is the authoritative lifecycle: the PostgreSQL side
        channel only learns about completed/failed finishes, so judging
        expiry from its own rows would leak every interrupted/cancelled
        task's records forever. Retention disabled (0, the default) and
        memory/non-owner mode both yield no ids.
        """
        if self._store is None or not self._owner:
            return []
        if retention_days is None:
            retention_days = float(settings.PERSISTENCE_RETENTION_DAYS or 0)
        retention = timedelta(days=max(0.0, float(retention_days)))
        if not retention:
            return []
        moment = now or datetime.now(UTC)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=UTC)
        cutoff = (moment - retention).isoformat()
        statuses = tuple(status.value for status in sorted(_TERMINAL, key=lambda s: s.value))
        return [uuid.UUID(row_id) for row_id in self._store.expired_terminal_task_ids(statuses, cutoff)]

    def create_task(
        self,
        intent: str,
        codebase_path: str = "./toy-repo",
        idempotency_key: str | None = None,
        request_hash: str | None = None,
        options: dict[str, Any] | None = None,
    ) -> TaskState:
        """Create a task, or return the existing row when the key and body match."""
        self._require_owner()
        if idempotency_key:
            existing = self.match_idempotency(idempotency_key, request_hash)
            if existing is not None:
                return existing
        task_id = uuid.uuid4()
        task = TaskState(
            task_id=task_id,
            intent=intent,
            codebase_path=codebase_path,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            options=dict(options) if isinstance(options, dict) else None,
        )
        self._tasks[task_id] = task
        try:
            self._persist(task)
        except sqlite3.Error as exc:
            self._forget(task_id)
            if idempotency_key and isinstance(exc, sqlite3.IntegrityError):
                existing = self.match_idempotency(idempotency_key, request_hash)
                if existing is not None:
                    return existing
            raise
        return task

    def has_codebase(self, path: str) -> bool:
        """An uploaded directory belongs to one task until that row is deleted."""
        if self._store is not None:
            return self._store.has_codebase(path)
        return any(task.codebase_path == path for task in self._tasks.values())

    def match_idempotency(self, key: str, request_hash: str | None) -> TaskState | None:
        """Look up before checking the filesystem: settlement consumes intake paths."""
        if self._store is None:
            match = next((t for t in self._tasks.values() if t.idempotency_key == key), None)
            if match is not None and match.request_hash != request_hash:
                raise IdempotencyConflictError(str(match.task_id))
            return match
        found = self._store.find_by_idempotency_key(key)
        if found is None:
            return None
        existing_id, existing_hash = found
        if request_hash != existing_hash:
            raise IdempotencyConflictError(existing_id)
        return self.get_task(uuid.UUID(existing_id))

    def claim_execution(self, task_id: uuid.UUID) -> bool:
        """Return True only for the first owner call that starts this task."""
        if self._store is not None and not self._owner:
            return False
        if task_id in self._started:
            return False
        task = self._tasks.get(task_id)
        if task is None or task.status != TaskStatus.PENDING:
            return False
        if self._store is not None and not self._store.try_claim(str(task_id)):
            task.status = TaskStatus.RUNNING
            return False
        self._started.add(task_id)
        return True

    def get_task(self, task_id: uuid.UUID) -> TaskState | None:
        """Return the task. A bound store is read from SQLite, not a stale cache."""
        if self._store is not None:
            fresh = self._store.get(str(task_id))
            if fresh is None:
                self._forget(task_id)
                return None
            if self._owner and not _is_terminal(fresh.status):
                self._tasks[fresh.task_id] = fresh
            return fresh
        return self._tasks.get(task_id)

    def list_tasks(
        self,
        *,
        status: TaskStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[TaskState], int]:
        """Newest first. A bound store is read from SQLite (also in a
        non-owner reader process), never from the possibly stale cache."""
        if self._store is not None:
            rows = self._store.list_tasks(
                status=status.value if status else None, limit=limit, offset=offset
            )
            return rows, self._store.count_tasks(status=status.value if status else None)
        # Insertion index breaks created_at ties (same tick) newest first,
        # matching the store's ``rowid DESC`` ordering.
        items = [
            task
            for _index, task in sorted(
                enumerate(self._tasks.values()),
                key=lambda pair: (pair[1].created_at, pair[0]),
                reverse=True,
            )
            if status is None or task.status == status
        ]
        return items[offset : offset + limit], len(items)

    def delete_task(self, task_id: uuid.UUID) -> bool:
        """Delete one terminal task: its artifacts first, then its row.

        Only terminal tasks may be deleted (``TaskNotDeletableError``
        otherwise) — a pending/running task must be cancelled first, so
        no worker can be mid-flight on the files being removed. Artifacts
        (result + origin bundles beside the database, and this task's own
        intake copy if settlement left one) go first: if that fails, the
        row is kept and the delete can simply be retried. Returns False
        when no such task exists.
        """
        from src.intake_lifecycle import delete_task_artifacts

        self._require_owner()
        task = self.get_task(task_id)
        if task is None:
            return False
        if not _is_terminal(task.status):
            raise TaskNotDeletableError(task.status.value)
        try:
            delete_task_artifacts(
                str(task.task_id), task.codebase_path, database_path=self.database_path
            )
        except (OSError, ValueError) as exc:
            raise TaskDeletionError(str(exc)) from exc
        deleted = self._store is None or self._store.delete(str(task_id))
        self._forget(task_id)
        return deleted

    def record_branch(self, task_id: uuid.UUID, branch: str) -> None:
        """Remember a branch that git already created while the task is still running.

        Status stays running. A later crash must not turn this into success.
        """
        self._require_owner()
        task = self._tasks.get(task_id)
        if task is None or _is_terminal(task.status):
            return
        payload = dict(task.result or {})
        payload["result_branch"] = branch
        payload["acceptance"] = "not_run"
        payload["demo_completed"] = False
        task.result = payload
        self._persist(task)

    def update_status(self, task_id: uuid.UUID, status: TaskStatus) -> None:
        """Update task status."""
        self._require_owner()
        task = self._tasks.get(task_id)
        if task is None or _is_terminal(task.status):
            return
        task.status = status
        if _is_terminal(status):
            task.completed_at = datetime.now(UTC)
        self._persist(task)

    def set_result(self, task_id: uuid.UUID, result: dict[str, Any]) -> None:
        """Set task result. An interrupted task stays interrupted."""
        self._require_owner()
        task = self._tasks.get(task_id)
        if task is None or _is_terminal(task.status):
            return
        from src.llm.redact import sanitize_payload

        task.result = sanitize_payload(result)
        task.status = TaskStatus.COMPLETED
        task.completed_at = datetime.now(UTC)
        self._persist(task)
        self._settle_intake(task)

    def set_error(
        self,
        task_id: uuid.UUID,
        error: str,
        *,
        code: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        """Record a failure. An interrupted task stays interrupted."""
        from src.llm.redact import sanitize, sanitize_payload

        self._require_owner()
        task = self._tasks.get(task_id)
        if task is None or _is_terminal(task.status):
            return
        task.error = sanitize(error)
        task.error_code = code
        if result is not None:
            task.result = sanitize_payload(result)
        task.status = TaskStatus.FAILED
        task.completed_at = datetime.now(UTC)
        self._persist(task)
        self._settle_intake(task)

    def set_cancelled(self, task_id: uuid.UUID, *, executor: str | None = None) -> bool:
        """Record a user-requested cancellation. Terminal rows are untouched.

        Returns True only when this call performed the transition, so the
        cancel endpoint and the ``CancelledError`` handler racing each other
        settle the intake exactly once. A branch recorded before the cancel
        is preserved (and settled like a failed task's), never promoted to
        an accepted result.
        """
        from src.llm.errors import MESSAGES
        from src.llm.redact import sanitize_payload

        self._require_owner()
        task = self._tasks.get(task_id)
        if task is None or _is_terminal(task.status):
            return False
        previous = dict(task.result) if isinstance(task.result, dict) else {}
        branch = str(previous.get("result_branch") or "")
        message = MESSAGES["task_cancelled"]
        if branch and "not an accepted result" not in message:
            message = f"{message} Branch {branch} was left for inspection and is not an accepted result."
        payload = previous
        payload.update(
            {
                "final_verdict": "FAIL",
                "error_code": "task_cancelled",
                "acceptance": "cancelled",
                "demo_completed": False,
                "result_branch": branch,
                "note": message,
            }
        )
        if executor is not None:
            payload["executor"] = executor
        task.result = sanitize_payload(payload)
        task.error = message
        task.error_code = "task_cancelled"
        task.status = TaskStatus.CANCELLED
        task.completed_at = datetime.now(UTC)
        self._persist(task)
        self._settle_intake(task)
        return True

    def _settle_intake(self, task: TaskState) -> None:
        from src.intake_lifecycle import settle_intake

        raw = ""
        if isinstance(task.result, dict):
            raw = str(task.result.get("result_branch") or "")
        settle_intake(
            task_id=str(task.task_id),
            status=task.status.value,
            codebase_path=task.codebase_path,
            result_branch=raw if raw.strip() else None,
            database_path=self.database_path or "",
            record_result_branch=lambda branch: self._record_recovered_branch(task, branch),
        )

    def _record_recovered_branch(self, task: TaskState, branch: str) -> bool:
        """Write one intake ref onto a failed or interrupted result.

        Status, acceptance, final verdict, error, and error code stay as they
        are. ``demo_completed`` is not changed.
        """
        from src.harness.workspace import published_branch_name

        if task.status not in (TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED):
            return False
        if branch != published_branch_name(str(task.task_id)):
            return False
        previous = None if task.result is None else dict(task.result)
        if previous and str(previous.get("result_branch") or "").strip():
            return False
        payload = dict(previous or {})
        payload["result_branch"] = branch
        task.result = payload
        try:
            self._persist(task)
        except Exception:
            logger.warning("Could not record the recovered result branch")
            task.result = previous
            return False
        if not self._recovered_branch_landed(task, branch, previous):
            task.result = previous
            try:
                self._persist(task)
            except Exception:
                logger.warning("Could not restore the task result after a failed branch write")
            return False
        return True

    def _recovered_branch_landed(self, task: TaskState, branch: str, previous: dict[str, Any] | None) -> bool:
        if self._store is None:
            return True
        fresh = self._store.get(str(task.task_id))
        if fresh is None or fresh.status != task.status:
            return False
        if fresh.error != task.error or fresh.error_code != task.error_code:
            return False
        if not isinstance(fresh.result, dict) or fresh.result.get("result_branch") != branch:
            return False
        before = previous or {}
        for key in ("acceptance", "final_verdict", "demo_completed"):
            if fresh.result.get(key) != before.get(key):
                return False
        return True

    async def emit_event(self, task_id: uuid.UUID, event: TaskEvent) -> None:
        """Emit an SSE event for a task."""
        from src.llm.redact import sanitize_payload

        self._require_owner()
        safe = TaskEvent(
            event=event.event,
            data=sanitize_payload(event.data) if isinstance(event.data, dict) else {},
            timestamp=event.timestamp,
        )
        task = self._tasks.get(task_id)
        if task is None or _is_terminal(task.status):
            return
        task.events.append(safe)
        self._persist(task)
        self._notify(task_id)

    async def event_stream(self, task_id: uuid.UUID, *, after: int = 0):
        """Replay the durable prefix, then follow changes from this subscriber's cursor.

        Only a wakeup bit is buffered per connection. The terminal snapshot
        occupies the next position after the last persisted progress event.
        """
        changed = asyncio.Event()
        listeners = self._listeners.setdefault(task_id, set())
        listeners.add(changed)
        try:
            while True:
                changed.clear()
                task = self._tasks.get(task_id) if self._owner else None
                if task is None:
                    task = self.get_task(task_id)
                if task is None:
                    return
                # Drain one snapshot without decoding every historical
                # event and the entire diff again for each replayed event.
                while after < len(task.events) and not changed.is_set():
                    after += 1
                    yield task.events[after - 1]
                if changed.is_set():
                    continue
                if _is_terminal(task.status):
                    if after == len(task.events):
                        yield TaskEvent(
                            event="task_complete",
                            data={
                                "task_id": str(task_id),
                                "status": task.status.value,
                                "result": task.result,
                                "error": task.error,
                                "error_code": task.error_code,
                            },
                        )
                    return

                # A read-only process cannot receive this owner's local wakeups.
                try:
                    await asyncio.wait_for(changed.wait(), timeout=30.0 if self._owner else 0.5)
                except TimeoutError:
                    if self._owner:
                        yield TaskEvent(event="heartbeat", data={"task_id": str(task_id)})
        finally:
            listeners.discard(changed)
            if not listeners and self._listeners.get(task_id) is listeners:
                del self._listeners[task_id]


# Global task manager instance
task_manager = TaskManager()
