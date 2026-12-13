from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class TaskCreateRequest(BaseModel):
    """Request body for creating a task."""

    intent: str = Field(
        ...,
        description="The user's functional request",
        max_length=10000,
    )
    codebase: dict = Field(
        default_factory=lambda: {"type": "local_path", "path": "./toy-repo"},
        description="Codebase info: type and path",
    )
    options: dict[str, Any] | None = Field(None, description="Optional overrides")


class TaskCreateResponse(BaseModel):
    """Response after creating a task."""

    task_id: uuid.UUID
    status: str
    sse_url: str


class TaskStatusResponse(BaseModel):
    """Response for task status query."""

    task_id: uuid.UUID
    status: str
    result: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None


class TaskListItem(BaseModel):
    """One row of ``GET /tasks``. The full ``result`` (diff, trace) stays
    behind ``GET /tasks/{id}``; a list that embedded it would not be a list."""

    task_id: uuid.UUID
    status: str
    intent: str = ""
    codebase_path: str = ""
    created_at: datetime | None = None
    completed_at: datetime | None = None
    error_code: str | None = None
    final_verdict: str | None = None
    acceptance: str | None = None
    result_branch: str | None = None


class TaskListResponse(BaseModel):
    """Response for ``GET /tasks``: newest first, ``total`` ignores paging."""

    tasks: list[TaskListItem] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class BatchDeleteRequest(BaseModel):
    """Request body for ``POST /tasks/batch-delete``.

    Duplicate ids are processed once (first occurrence wins); the list
    must hold 1-100 ids.
    """

    task_ids: list[uuid.UUID] = Field(..., min_length=1, max_length=100)


class TaskDeleteFailure(BaseModel):
    """One id a batch delete refused, with the same code the single
    ``DELETE /tasks/{id}`` would have answered."""

    task_id: uuid.UUID
    error_code: str
    detail: str


class BatchDeleteResponse(BaseModel):
    """Per-id outcome of a batch delete, in (de-duplicated) request order.

    There is no cross-id transaction: each id is deleted with the single
    delete semantics, successes stay deleted, and failures are listed
    here instead of aborting the batch.
    """

    deleted: list[uuid.UUID] = Field(default_factory=list)
    failed: list[TaskDeleteFailure] = Field(default_factory=list)
    total: int = 0


class TaskTraceResponse(BaseModel):
    """Response for ``GET /tasks/{id}/trace`` (design doc 12.1, ``traces``).

    ``trace`` is the timeline (one entry per PGE step) and ``summary`` the
    run-level statistics.  Steps are returned as-is rather than through a strict
    model: the trace is the raw record of what happened, and re-shaping it would
    defeat the point of having it.
    """

    task_id: uuid.UUID
    trace: list[dict[str, Any]] = Field(default_factory=list)
    summary: dict[str, Any] = Field(default_factory=dict)
    trace_id: str | None = None
    total_tokens: int | None = None
    total_duration_ms: int | None = None
    estimated_cost_cny: float | None = None
    created_at: datetime | None = None


class ReplayRequest(BaseModel):
    """Optional body for ``POST /tasks/{id}/replay``.

    ``workspace_root`` is where to look for the files the recorded calls
    referred to.  Omit it and the replay still runs — the structural comparison
    needs no filesystem — but every tool call is reported as ``unavailable``
    rather than silently passing.
    """

    workspace_root: str | None = Field(
        None, description="Directory to rebase recorded sprint-workspace paths onto"
    )
    max_calls: int = Field(100, ge=1, le=1000, description="Cap on tool calls to re-execute")


class TaskReplayResponse(BaseModel):
    """Response for ``POST /tasks/{id}/replay`` (design doc 6.2)."""

    task_id: uuid.UUID
    verdict: str
    comparison_basis: str
    consistency: dict[str, int] = Field(default_factory=dict)
    steps_total: int = 0
    steps_replayed: int = 0
    truncated: bool = False
    steps: list[dict[str, Any]] = Field(default_factory=list)


class EvaluationRecord(BaseModel):
    """One ``evaluations`` row."""

    sprint_number: int | None = None
    verdict: str
    dimensions: dict[str, Any] = Field(default_factory=dict)
    blocking_issues: list[Any] | None = None
    non_blocking_issues: list[Any] | None = None
    created_at: datetime | None = None


class TaskEvaluationsResponse(BaseModel):
    """Response for ``GET /tasks/{id}/eval``."""

    task_id: uuid.UUID
    evaluations: list[EvaluationRecord] = Field(default_factory=list)
