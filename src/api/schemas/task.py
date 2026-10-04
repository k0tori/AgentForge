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


class TaskTraceResponse(BaseModel):
    """Response for ``GET /tasks/{id}/trace`` (design doc 12.1, ``traces``).

    Entries are returned as-is rather than through a strict model: the trace is
    the raw record of what the Generator did, and re-shaping it would defeat the
    point of having it.
    """

    task_id: uuid.UUID
    trace: list[dict[str, Any]] = Field(default_factory=list)
    total_tokens: int | None = None
    total_duration_ms: int | None = None
    estimated_cost_cny: float | None = None
    created_at: datetime | None = None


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
