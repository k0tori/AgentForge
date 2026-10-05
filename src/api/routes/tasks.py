from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.api.schemas.task import (
    EvaluationRecord,
    ReplayRequest,
    TaskCreateRequest,
    TaskCreateResponse,
    TaskEvaluationsResponse,
    TaskReplayResponse,
    TaskStatusResponse,
    TaskTraceResponse,
)
from src.api.task_manager import TaskEvent, TaskStatus, task_manager
from src.harness.observability.replay import DEFAULT_MAX_CALLS, ReplayEngine
from src.storage import repositories as repo
from src.storage.database import get_db
from src.storage.persistence import default_recorder as persistence
from src.workflow.graph import run_task

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/tasks", tags=["tasks"])

# Store background task references to prevent garbage collection
_background_tasks: set[asyncio.Task] = set()


def _validate_codebase_path(path: str) -> str:
    """Validate codebase path to prevent path traversal attacks."""
    # Resolve to absolute path
    resolved = Path(path).resolve()

    # Check for path traversal attempts
    if ".." in path:
        raise HTTPException(status_code=400, detail="Path traversal not allowed")

    # For safety, only allow relative paths within current working directory
    cwd = Path.cwd().resolve()
    if not str(resolved).startswith(str(cwd)):
        raise HTTPException(status_code=400, detail="Path must be within project directory")

    return str(resolved)


@router.post("/", response_model=TaskCreateResponse, status_code=202)
async def create_task(request: TaskCreateRequest) -> TaskCreateResponse:
    """Create a new task and start PGE execution."""
    # Validate and create task in manager
    codebase_path = request.codebase.get("path", "./toy-repo")
    codebase_path = _validate_codebase_path(codebase_path)

    task = await task_manager.create_task(
        intent=request.intent,
        codebase_path=codebase_path,
    )

    # Start background execution with proper error handling
    bg_task = asyncio.create_task(_execute_task(task.task_id, request.intent, codebase_path))
    _background_tasks.add(bg_task)
    bg_task.add_done_callback(_background_tasks.discard)

    return TaskCreateResponse(
        task_id=task.task_id,
        status=task.status.value,
        sse_url=f"/api/v1/tasks/{task.task_id}/stream",
    )


async def _execute_task(task_id: uuid.UUID, intent: str, codebase_path: str) -> None:
    """Execute PGE task in background."""
    try:
        # Update status to running
        await task_manager.update_status(task_id, TaskStatus.RUNNING)
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="status_change", data={"status": "running"}),
        )

        # Emit progress event
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="step_update", data={"agent": "planner", "step": "starting"}),
        )

        # Run PGE flow
        result = await run_task(
            request=intent,
            codebase_path=codebase_path,
            task_id=str(task_id),
        )

        # Emit completion event
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="step_update", data={"agent": "evaluator", "step": "complete"}),
        )

        # Set result
        await task_manager.set_result(task_id, {
            "final_verdict": result.get("final_verdict"),
            "sprint_contract": result.get("sprint_contract", []),
            "code_diff": result.get("code_diff", ""),
            "execution_trace_summary": len(result.get("execution_trace", [])),
            "cost_breakdown": result.get("cost_breakdown", {}),
        })

    except Exception as e:
        # Set error
        await task_manager.set_error(task_id, str(e))
        await task_manager.emit_event(
            task_id,
            TaskEvent(event="error", data={"error": str(e)}),
        )


@router.get("/{task_id}", response_model=TaskStatusResponse)
async def get_task(task_id: uuid.UUID) -> TaskStatusResponse:
    """Get task status and result."""
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    return TaskStatusResponse(
        task_id=task.task_id,
        status=task.status.value,
        result=task.result,
    )


@router.get("/{task_id}/stream")
async def stream_task(task_id: uuid.UUID):
    """Stream task execution events via SSE."""
    task = task_manager.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    async def event_generator():
        async for event in task_manager.event_stream(task_id):
            yield {
                "event": event.event,
                "data": event.data.model_dump_json() if hasattr(event.data, "model_dump_json") else str(event.data),
            }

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
