from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import sqlite3
import uuid
from contextlib import aclosing
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from fastapi.responses import Response
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.api.schemas.task import (
    BatchDeleteRequest,
    BatchDeleteResponse,
    EvaluationRecord,
    ReplayRequest,
    TaskCreateRequest,
    TaskCreateResponse,
    TaskDeleteFailure,
    TaskEvaluationsResponse,
    TaskListItem,
    TaskListResponse,
    TaskReplayResponse,
    TaskStatusResponse,
    TaskTraceResponse,
)
from src.api.task_manager import (
    IdempotencyConflictError,
    TaskDeletionError,
    TaskEvent,
    TaskNotDeletableError,
    TaskState,
    TaskStatus,
    WorkerBusyError,
    task_manager,
)
from src.config import settings
from src.harness.deadline import DeadlineExceededError
from src.harness.observability.replay import DEFAULT_MAX_CALLS, ReplayEngine
from src.harness.publish_guard import PublishRejectedError
from src.harness.workspace import published_branch_name
from src.intake_lifecycle import (
    discard_rebuilt_intake,
    load_task_bundle,
    locate_intake_token,
    materialize_origin_snapshot,
    save_origin_snapshot,
)
from src.llm.errors import MESSAGES
from src.llm.redact import sanitize
from src.result_branch import BundleRejectedError
from src.storage import repositories as repo
from src.storage.database import get_db
from src.storage.persistence import default_recorder as persistence
from src.workflow.deterministic import run_deterministic_change
from src.workflow.failures import classify_exception, outcome_failed
from src.workflow.graph import run_task

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tasks", tags=["tasks"])

# Store background task references to prevent garbage collection
_background_tasks: set[asyncio.Task] = set()
#: Live handles by task id, so POST /tasks/{id}/cancel can reach the worker.
_running_tasks: dict[uuid.UUID, asyncio.Task] = {}
_interrupting: set[uuid.UUID] = set()
_CANCEL_WAIT_SECONDS = 30.0
_TERMINAL_STATUSES = frozenset(
    {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED}
)
_RETRYABLE_STATUSES = frozenset({TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED})


def _spawn(task_id: uuid.UUID, intent: str, codebase_path: str, options: dict) -> bool:
    """Claim and start one execution, registering its handle for cancel."""
    if not task_manager.claim_execution(task_id):
        return False
    bg_task = asyncio.create_task(_execute_task(task_id, intent, codebase_path, options))
    _background_tasks.add(bg_task)
    _running_tasks[task_id] = bg_task

    def _done(done_task: asyncio.Task, tid: uuid.UUID = task_id) -> None:
        _background_tasks.discard(done_task)
        _running_tasks.pop(tid, None)

    bg_task.add_done_callback(_done)
    return True


async def shutdown_workers() -> None:
    """Drain workers before releasing ownership of the task database."""
    workers = dict(_running_tasks)
    _interrupting.update(workers)
    try:
        for handle in workers.values():
            if not handle.done() and not handle.cancelling():
                handle.cancel()
        if workers:
            await asyncio.gather(*workers.values(), return_exceptions=True)
        # Includes claimed rows whose coroutine never started.
        task_manager.mark_interrupted()
    finally:
        _interrupting.difference_update(workers)


def _capture_origin_snapshot(task_id: uuid.UUID, codebase_path: str) -> None:
    """Best-effort: a failed snapshot only means a later retry may 409.

    For intake copies this stores the pre-execution HEAD beside the task
    database so the task can be retried after its intake is settled.
    """
    try:
        save_origin_snapshot(
            str(task_id), codebase_path, database_path=task_manager.database_path or ""
        )
    except Exception:
        logger.warning("Origin snapshot capture failed for task %s", task_id)


def _status_response(task) -> TaskStatusResponse:
    return TaskStatusResponse(
        task_id=task.task_id,
        status=task.status.value,
        result=task.result,
        error=task.error,
        error_code=task.error_code,
    )


def _list_item(task) -> TaskListItem:
    result = task.result if isinstance(task.result, dict) else {}
    return TaskListItem(
        task_id=task.task_id,
        status=task.status.value,
        intent=task.intent,
        codebase_path=task.codebase_path,
        created_at=task.created_at,
        completed_at=task.completed_at,
        error_code=task.error_code,
        final_verdict=result.get("final_verdict"),
        acceptance=result.get("acceptance"),
        result_branch=result.get("result_branch"),
    )


def _validate_codebase_path(path: str) -> str:
    """Validate codebase path to prevent path traversal attacks."""
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise HTTPException(status_code=400, detail="Invalid path")
    cwd = Path.cwd().resolve()
    try:
        resolved = Path(path).resolve()
        resolved.relative_to(cwd)
    except (OSError, RuntimeError, ValueError):
        raise HTTPException(status_code=400, detail="Path must be within project directory") from None
    return str(resolved)


def _assert_deterministic_codebase(original: str, resolved: str) -> None:
    """Demo writes may only target a real directory under .agentforge/."""
    agentforge = Path.cwd() / ".agentforge"
    if agentforge.is_symlink():
        raise HTTPException(status_code=400, detail="deterministic codebase must not be reached through a symlink")
    root = agentforge.resolve()
    resolved_path = Path(resolved)
    if not resolved_path.is_dir():
        raise HTTPException(status_code=400, detail="deterministic codebase must be a directory under .agentforge/")
    try:
        resolved_path.relative_to(root)
    except ValueError:
        raise HTTPException(
            status_code=400,
            detail="deterministic codebase must be a directory under .agentforge/",
        ) from None
    probe = Path(original)
    if not probe.is_absolute():
        probe = Path.cwd() / probe
    walking = Path(probe.anchor) if probe.is_absolute() else Path.cwd()
    parts = probe.parts[1:] if probe.is_absolute() else probe.parts
    for part in parts:
        walking = walking / part
        if walking.is_symlink():
            raise HTTPException(status_code=400, detail="deterministic codebase must not be reached through a symlink")


def _request_hash(intent: str, codebase_path: str, options: dict) -> str:
    body = {
        "change": options.get("change"),
        "codebase_path": codebase_path,
        "executor": options.get("executor", "pge"),
        "intent": intent,
    }
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _sse_payload(data: object) -> str:
    """Serialize an SSE data field as JSON."""
    if isinstance(data, str):
        return data
    return json.dumps(data, default=str)


def _created(task: TaskState) -> TaskCreateResponse:
    return TaskCreateResponse(
        task_id=task.task_id,
        status=task.status.value,
        sse_url=f"/api/v1/tasks/{task.task_id}/stream",
    )


async def _before_create() -> None:
    try:
        task_manager.require_owner()
    except WorkerBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    task_manager.cleanup_old_tasks()
    task_manager.cleanup_expired_bundles()
    expired_record_ids = task_manager.expired_terminal_task_ids()
    if expired_record_ids:
        await persistence.cleanup_expired_records(expired_record_ids)


def _check_executor(options: dict) -> None:
    executor = options.get("executor", "pge")
    if executor not in ("pge", "deterministic"):
        raise HTTPException(status_code=400, detail="executor must be pge or deterministic")
    if executor == "deterministic" and not settings.DETERMINISTIC_EXECUTOR:
        raise HTTPException(
            status_code=403,
            detail="deterministic executor is disabled; set DETERMINISTIC_EXECUTOR=1 to run the demo",
        )


@router.post("/", response_model=TaskCreateResponse, status_code=202)
async def create_task(request: TaskCreateRequest) -> TaskCreateResponse:
    """Create a new task and start PGE execution."""
    original = request.codebase.get("path", "./toy-repo")
    codebase_path = _validate_codebase_path(original)

    options = request.options or {}
    _check_executor(options)
    idempotency_key = options.get("idempotency_key")
    if idempotency_key is not None and not isinstance(idempotency_key, str):
        raise HTTPException(status_code=400, detail="idempotency_key must be a string")
    if isinstance(idempotency_key, str) and not idempotency_key.strip():
        raise HTTPException(status_code=400, detail="idempotency_key must be non-empty")
    await _before_create()
    stored_options = {key: value for key, value in options.items() if key != "idempotency_key"}
    fingerprint = _request_hash(request.intent, codebase_path, options)
    try:
        # No await between lookup and insert: the single owner claims an
        # intake exactly once. A replay must not re-snapshot a consumed path.
        if idempotency_key:
            existing = task_manager.match_idempotency(idempotency_key, fingerprint)
            if existing is not None:
                return _created(existing)
        if Path(codebase_path).is_relative_to(Path.cwd().resolve() / ".agentforge" / "intake"):
            if locate_intake_token(codebase_path) is None:
                raise HTTPException(status_code=409, detail="upload is not available; upload a fresh copy")
            if task_manager.has_codebase(codebase_path):
                raise HTTPException(status_code=409, detail="upload already belongs to a task; upload a fresh copy")
        if options.get("executor") == "deterministic":
            _assert_deterministic_codebase(original, codebase_path)
        task = task_manager.create_task(
            intent=request.intent,
            codebase_path=codebase_path,
            idempotency_key=idempotency_key,
            request_hash=fingerprint,
            options=stored_options,
        )
    except IdempotencyConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"idempotency key already belongs to a different request: {exc.task_id}",
        ) from None
    except WorkerBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except sqlite3.Error:
        raise HTTPException(status_code=503, detail="Task database unavailable") from None
    _capture_origin_snapshot(task.task_id, codebase_path)
    _spawn(task.task_id, request.intent, codebase_path, options)

    return _created(task)


async def _execute_task(
    task_id: uuid.UUID,
    intent: str,
    codebase_path: str,
    options: dict | None = None,
) -> None:
    """Execute a task in the background. Deterministic mode does not call a model."""
    selected = (options or {}).get("executor", "pge")
    try:
        # Update status to running
        task_manager.update_status(task_id, TaskStatus.RUNNING)
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="status_change", data={"status": "running"}),
        )

        # Emit progress event
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="step_update", data={"agent": "planner", "step": "starting"}),
        )

        if selected == "deterministic":
            result = await run_deterministic_change(
                codebase_path=codebase_path,
                task_id=str(task_id),
                change=(options or {}).get("change") or {},
                on_published=lambda branch: task_manager.record_branch(task_id, branch),
            )
            await task_manager.emit_event(
                task_id,
                TaskEvent(event="step_update", data={"agent": "deterministic", "step": "demo_published"}),
            )
        else:
            result = await run_task(
                request=intent,
                codebase_path=codebase_path,
                task_id=str(task_id),
            )
            if not outcome_failed(result):
                await task_manager.emit_event(
                    task_id,
                    TaskEvent(event="step_update", data={"agent": "evaluator", "step": "complete"}),
                )

        if task_id in _interrupting:
            return
        trace = result.get("execution_trace", [])
        summary = result.get("execution_trace_summary")
        if summary is None:
            summary = len(trace) if isinstance(trace, list) else 0
        public = {
            "final_verdict": result.get("final_verdict"),
            "error_code": result.get("error_code"),
            "acceptance": result.get("acceptance"),
            "demo_completed": bool(result.get("demo_completed", False)),
            "executor": result.get("executor", "pge"),
            "note": result.get("note"),
            "degradations": result.get("degradations") or [],
            "sprint_contract": result.get("sprint_contract", []),
            "code_diff": result.get("code_diff", ""),
            "execution_trace_summary": summary,
            "cost_breakdown": result.get("cost_breakdown", {}),
            "trace": None if outcome_failed(result) else result.get("trace"),
            "result_branch": result.get("result_branch"),
        }
        if selected != "deterministic" and outcome_failed(result):
            message = sanitize(str(result.get("error") or result.get("note") or "The task failed."))
            code = result.get("error_code") or "task_failed"
            await task_manager.emit_event(
                task_id,
                TaskEvent(event="error", data={"error": message, "error_code": code}),
            )
            task_manager.set_error(task_id, message, code=code, result=public)
            return
        task_manager.set_result(task_id, public)

    except asyncio.CancelledError:
        # The shutdown path settles all unfinished rows after the workers
        # have stopped. Only a user cancellation should record cancelled.
        if task_id in _interrupting:
            raise
        executor_name = (options or {}).get("executor", "pge")
        task_manager.set_cancelled(
            task_id, executor=executor_name if isinstance(executor_name, str) else "pge"
        )
        raise
    except DeadlineExceededError as exc:
        logger.error("Task %s stopped at the deadline", task_id)
        branch = exc.branch or ""
        message = MESSAGES["execution_timeout"]
        if branch:
            message += f" Branch {branch} was left for inspection and is not an accepted result."
        task_manager.set_error(task_id, message, code="execution_timeout", result={
            "final_verdict": "FAIL",
            "error_code": "execution_timeout",
            "acceptance": "failed",
            "executor": selected,
            "demo_completed": False,
            "result_branch": branch,
            "residual_branch": branch,
            "note": message,
        })
    except PublishRejectedError as exc:
        logger.error("Task %s publish rejected: %s", task_id, sanitize(str(exc)))
        branch = exc.branch or ""
        message = str(exc)
        if branch:
            message += f" Branch {branch} was left for inspection and is not an accepted result."
        task_manager.set_error(task_id, message, code=exc.code, result={
            "final_verdict": "FAIL",
            "error_code": exc.code,
            "acceptance": "failed",
            "executor": selected,
            "demo_completed": False,
            "result_branch": branch,
            "residual_branch": branch,
            "note": message,
        })
    except Exception as exc:
        logger.error("Task %s failed: %s: %s", task_id, type(exc).__name__, sanitize(str(exc)))
        if selected == "deterministic" and isinstance(exc, ValueError):
            code, message = "demo_rejected", sanitize(str(exc))
        else:
            code, message = classify_exception(exc)
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="error", data={"error": message, "error_code": code}),
        )
        task_manager.set_error(task_id, message, code=code, result={
            "final_verdict": "FAIL",
            "error_code": code,
            "acceptance": "failed",
            "executor": (options or {}).get("executor", "pge"),
            "demo_completed": False,
            "note": message,
        })


@router.get("/", response_model=TaskListResponse)
async def list_tasks(
    status: TaskStatus | None = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> TaskListResponse:
    """List tasks newest first. ``total`` counts the filtered set, not the page."""
    tasks, total = task_manager.list_tasks(status=status, limit=limit, offset=offset)
    return TaskListResponse(
        tasks=[_list_item(task) for task in tasks],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{task_id}", response_model=TaskStatusResponse)
async def get_task(task_id: uuid.UUID) -> TaskStatusResponse:
    """Get task status and result."""
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    return _status_response(task)


@router.post("/{task_id}/cancel", response_model=TaskStatusResponse)
async def cancel_task(task_id: uuid.UUID) -> TaskStatusResponse:
    """Cancel a pending or running task. Cancelling a terminal task is a
    no-op that returns its current status, so a second cancel is safe.

    The worker's asyncio task is cancelled and awaited (bounded) so its
    cleanup runs before the intake is settled; a task still unwinding
    after the bound is marked cancelled anyway and its late handlers are
    ignored as terminal.
    """
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status in _TERMINAL_STATUSES:
        return _status_response(task)

    handle = _running_tasks.get(task_id)
    if handle is not None and not handle.done():
        handle.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(handle), timeout=_CANCEL_WAIT_SECONDS)
        except (asyncio.CancelledError, TimeoutError):
            pass
        except Exception:
            logger.warning("Task %s raised while unwinding after cancel", task_id)

    options = task.options if isinstance(task.options, dict) else {}
    executor_name = options.get("executor")
    if not isinstance(executor_name, str):
        result = task.result if isinstance(task.result, dict) else {}
        executor_name = result.get("executor") if isinstance(result.get("executor"), str) else None
    try:
        task_manager.set_cancelled(task_id, executor=executor_name)
    except WorkerBusyError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    fresh = task_manager.get_task(task_id) or task
    return _status_response(fresh)


@router.post("/{task_id}/retry", response_model=TaskCreateResponse, status_code=202)
async def retry_task(task_id: uuid.UUID) -> TaskCreateResponse:
    """Retry a failed, interrupted or cancelled task as a new task.

    The new row reuses the original intent, codebase path and stored
    options under a fresh id. It refuses (409) tasks that are not in a
    retryable state. When the original path is gone — the normal case
    for an uploaded intake after terminal settlement — a fresh intake
    copy is rebuilt from the origin snapshot taken at creation; only
    when no usable snapshot exists does it 409 rather than invent a
    codebase.
    """
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status not in _RETRYABLE_STATUSES:
        raise HTTPException(
            status_code=409,
            detail=f"task is {task.status.value}; only failed, interrupted or cancelled tasks can be retried",
        )
    options = dict(task.options or {})
    options.setdefault("executor", "pge")
    _check_executor(options)
    await _before_create()
    candidate = Path(task.codebase_path)
    rebuilt = None
    # Never let a retry settle a previous task's only remaining copy.
    # A failed bundle export can leave the original intake on disk.
    if not candidate.is_dir() or locate_intake_token(task.codebase_path) is not None:
        rebuilt = materialize_origin_snapshot(str(task.task_id), database_path=task_manager.database_path or "")
        if rebuilt is None:
            raise HTTPException(
                status_code=409,
                detail="codebase is no longer available to retry from this task",
            )
    try:
        original = str(rebuilt or candidate)
        codebase_for_new = _validate_codebase_path(original)
        if options["executor"] == "deterministic":
            _assert_deterministic_codebase(original, codebase_for_new)
        new_task = task_manager.create_task(
            intent=task.intent,
            codebase_path=codebase_for_new,
            request_hash=_request_hash(task.intent, codebase_for_new, options),
            options=options,
        )
    except Exception as exc:
        if rebuilt is not None:
            discard_rebuilt_intake(rebuilt)
        if isinstance(exc, (sqlite3.Error, WorkerBusyError)):
            raise HTTPException(status_code=503, detail="Task database unavailable") from None
        raise
    _capture_origin_snapshot(new_task.task_id, codebase_for_new)
    _spawn(new_task.task_id, task.intent, codebase_for_new, options)
    return _created(new_task)


async def _delete_one_task(task_id: uuid.UUID, session: AsyncSession) -> tuple[str, str]:
    """Delete one task with the single-delete semantics, without raising.

    Returns ``(outcome_code, detail)`` where the code is one of
    ``deleted``, ``not_found``, ``not_terminal``,
    ``persistence_unavailable``, ``worker_busy`` or ``artifact_failed``.
    The single endpoint maps these to HTTP statuses; the batch endpoint
    reports them per id. Transaction boundary is per task: the Postgres
    step commits on its own, then the local artifacts and row go — a
    failure never rolls back an earlier id in a batch.
    """
    task = task_manager.get_task(task_id)
    if not task:
        return "not_found", "Task not found"
    if task.status not in _TERMINAL_STATUSES:
        return (
            "not_terminal",
            f"task is {task.status.value}; only terminal tasks can be deleted",
        )
    try:
        task_manager.require_owner()
    except WorkerBusyError as exc:
        return "worker_busy", str(exc)

    if persistence.enabled:
        try:
            await repo.delete_task_records(session, task_id)
            await session.commit()
        except Exception:
            try:
                await session.rollback()
            except Exception:
                pass
            return "persistence_unavailable", "Persistence layer unavailable; task was kept"

    try:
        deleted = task_manager.delete_task(task_id)
    except WorkerBusyError as exc:
        return "worker_busy", str(exc)
    except TaskNotDeletableError as exc:
        return "not_terminal", str(exc)
    except TaskDeletionError:
        return "artifact_failed", "task artifacts could not be removed; task was kept"
    if not deleted:
        return "not_found", "Task not found"
    return "deleted", ""


_DELETE_HTTP_STATUS = {
    "not_found": 404,
    "not_terminal": 409,
    "persistence_unavailable": 503,
    "worker_busy": 503,
    "artifact_failed": 500,
}


@router.delete("/{task_id}", status_code=204)
async def delete_task(
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
) -> Response:
    """Delete one terminal task and everything stored under it.

    Semantics, in order: unknown id 404; a pending/running task 409
    (cancel it first — no worker is ever deleted out from under its
    files); a non-owner process 503 before anything is touched. When
    persistence is enabled the side-channel records (trace, evaluations,
    sprints, contracts, scores) are deleted in one transaction first —
    if that fails the answer is 503 and the task is kept intact. Then
    the local artifacts (result + origin bundles beside the task
    database, and this task's own intake copy if one survived) and
    finally the SQLite task row. A failure in that local phase answers
    500 with the row kept, so the delete can be retried.
    """
    outcome, detail = await _delete_one_task(task_id, session)
    if outcome == "deleted":
        return Response(status_code=204)
    raise HTTPException(status_code=_DELETE_HTTP_STATUS[outcome], detail=detail)


@router.post("/batch-delete", response_model=BatchDeleteResponse)
async def batch_delete_tasks(
    request: BatchDeleteRequest,
    session: AsyncSession = Depends(get_db),
) -> BatchDeleteResponse:
    """Delete many terminal tasks, reporting the outcome per id.

    Best-effort by design: there is no cross-id transaction. Ids are
    processed once, in request order, each with the full single-delete
    semantics (Postgres transaction per id, then local artifacts and
    row). A refused id — unknown, not terminal, persistence unavailable,
    artifacts stuck — lands in ``failed`` with the same error code the
    single delete would have answered, and the batch continues;
    already-deleted ids stay deleted. The response is therefore 200
    even when every id failed; only a malformed request (empty list,
    over 100 ids, bad uuid) is a 422.
    """
    seen: set[uuid.UUID] = set()
    unique_ids: list[uuid.UUID] = []
    for task_id in request.task_ids:
        if task_id not in seen:
            seen.add(task_id)
            unique_ids.append(task_id)

    deleted: list[uuid.UUID] = []
    failed: list[TaskDeleteFailure] = []
    for task_id in unique_ids:
        outcome, detail = await _delete_one_task(task_id, session)
        if outcome == "deleted":
            deleted.append(task_id)
        else:
            failed.append(TaskDeleteFailure(task_id=task_id, error_code=outcome, detail=detail))
    return BatchDeleteResponse(deleted=deleted, failed=failed, total=len(unique_ids))


@router.get("/{task_id}/bundle")
async def get_task_bundle(task_id: uuid.UUID) -> Response:
    """Return one recorded result branch as a git bundle.

    Completed, failed, interrupted and cancelled tasks all use this route. The branch must
    already be stored as ``result_branch`` and must be this task's own
    ``agentforge/<task-id>`` ref. Settlement records that name for a failed or
    interrupted task when the ref is already on this task's intake and the row
    had none. A failure that never had the ref stays 404. The response does not
    change the task status.
    """
    task = task_manager.get_task(task_id)
    expected = published_branch_name(str(task_id))
    recorded = ""
    exportable = {TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.INTERRUPTED, TaskStatus.CANCELLED}
    if task is not None and task.status in exportable and isinstance(task.result, dict):
        recorded = str(task.result.get("result_branch") or "")
    if task is None or recorded != expected:
        raise HTTPException(status_code=404, detail="result branch is not available")
    try:
        payload = load_task_bundle(
            task_id=str(task.task_id),
            branch=expected,
            codebase_path=task.codebase_path,
            database_path=task_manager.database_path or "",
        )
    except BundleRejectedError as exc:
        raise HTTPException(status_code=404, detail="result branch is not available") from exc
    return Response(content=payload, media_type="application/octet-stream")


@router.get("/{task_id}/stream")
async def stream_task(task_id: uuid.UUID, last_event_id: Annotated[int, Header(ge=0)] = 0):
    """Follow a task, resuming after the one-based Last-Event-ID on reconnect."""
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    terminal = task.status in _TERMINAL_STATUSES
    if last_event_id > len(task.events) + int(terminal):
        raise HTTPException(status_code=400, detail="Last-Event-ID is ahead of this task")
    if terminal and last_event_id == len(task.events) + 1:
        # HTTP 204 tells an EventSource client to stop reconnecting.
        return Response(status_code=204)

    async def event_generator():
        cursor = last_event_id
        async with aclosing(task_manager.event_stream(task_id, after=cursor)) as stream:
            async for event in stream:
                frame = {"event": event.event, "data": _sse_payload(event.data)}
                if event.event != "heartbeat":
                    cursor += 1
                    frame["id"] = str(cursor)
                yield frame

    return EventSourceResponse(event_generator())


@router.get("/{task_id}/events", response_model=list[TaskEvent])
async def get_task_events(task_id: uuid.UUID) -> list[TaskEvent]:
    """Get all events for a task."""
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    return task.events


def _persistence_guard() -> None:
    """Fail loudly rather than answering "not found" when persistence is off.

    Without this the endpoints would return 404 for every task when
    ``ENABLE_PERSISTENCE`` is false, which reads as "this task has no trace"
    instead of "this deployment does not record traces".
    """
    if not persistence.enabled:
        raise HTTPException(status_code=503, detail="Persistence is disabled (ENABLE_PERSISTENCE=false)")


def _split_trace(trace_data: object) -> tuple[list, dict, str | None]:
    """Split stored ``trace_data`` into ``(timeline, summary, trace_id)``.

    Rows written before 2026-10-05 hold the Generator's raw per-call log as a
    bare list.  Those have no timeline and no summary; they are surfaced as the
    timeline so the endpoint stays readable, but they are not replayable and the
    replay endpoint says so rather than pretending.
    """
    if isinstance(trace_data, dict):
        return (
            list(trace_data.get("timeline") or []),
            dict(trace_data.get("summary") or {}),
            trace_data.get("trace_id"),
        )
    if isinstance(trace_data, list):
        return list(trace_data), {}, None
    return [], {}, None


async def _load_trace(session: AsyncSession, task_id: uuid.UUID):
    """Fetch the latest trace, translating failures into HTTP status codes."""
    _persistence_guard()
    try:
        trace = await repo.get_latest_trace(session, task_id)
    except Exception as exc:
        # The database is a side channel — a read failure here is a 503, not a 500.
        raise HTTPException(status_code=503, detail="Persistence layer unavailable") from exc

    if trace is None:
        raise HTTPException(status_code=404, detail="No trace recorded for this task")
    return trace


@router.get("/{task_id}/trace", response_model=TaskTraceResponse)
async def get_task_trace(
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
) -> TaskTraceResponse:
    """Return the persisted structured trace of a task (design doc 12.1, 6.1)."""
    trace = await _load_trace(session, task_id)
    timeline, summary, trace_id = _split_trace(trace.trace_data)

    return TaskTraceResponse(
        task_id=task_id,
        trace=timeline,
        summary=summary,
        trace_id=trace_id,
        total_tokens=trace.total_tokens,
        total_duration_ms=trace.total_duration_ms,
        estimated_cost_cny=trace.estimated_cost_cny,
        created_at=trace.created_at,
    )


@router.post("/{task_id}/replay", response_model=TaskReplayResponse)
async def replay_task(
    task_id: uuid.UUID,
    request: ReplayRequest | None = None,
    session: AsyncSession = Depends(get_db),
) -> TaskReplayResponse:
    """Replay a recorded execution and report what matched (design doc 6.2).

    Read-only by construction: only tools annotated ``readOnlyHint`` are
    re-executed, and everything else is reported as skipped.  Omit
    ``workspace_root`` and the structural comparison still runs — the tool calls
    come back as ``unavailable`` rather than quietly passing.
    """
    trace = await _load_trace(session, task_id)

    engine = ReplayEngine(
        trace.trace_data if isinstance(trace.trace_data, dict) else {},
        workspace_root=request.workspace_root if request else None,
    )
    report = await engine.replay(max_calls=request.max_calls if request else DEFAULT_MAX_CALLS)

    return TaskReplayResponse(
        task_id=task_id,
        verdict=report["verdict"],
        comparison_basis=report["comparison_basis"],
        consistency=report["consistency"],
        steps_total=report["steps_total"],
        steps_replayed=report["steps_replayed"],
        truncated=report["truncated"],
        steps=report["steps"],
    )


@router.get("/{task_id}/eval", response_model=TaskEvaluationsResponse)
async def get_task_evaluations(
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_db),
) -> TaskEvaluationsResponse:
    """Return the persisted Evaluator reports of a task, oldest first."""
    _persistence_guard()
    try:
        evaluations = await repo.list_evaluations(session, task_id)
        sprints = {s.id: s.sprint_number for s in await repo.list_sprints(session, task_id)}
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Persistence layer unavailable") from exc

    return TaskEvaluationsResponse(
        task_id=task_id,
        evaluations=[
            EvaluationRecord(
                sprint_number=sprints.get(e.sprint_id),
                verdict=e.verdict,
                dimensions=e.dimensions or {},
                blocking_issues=e.blocking_issues,
                non_blocking_issues=e.non_blocking_issues,
                created_at=e.created_at,
            )
            for e in evaluations
        ],
    )
