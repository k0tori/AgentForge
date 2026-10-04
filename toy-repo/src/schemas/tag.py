from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class TagCreate(BaseModel):
    """Request body for creating a tag."""

    name: str = Field(..., min_length=1, max_length=50)


class TagUpdate(BaseModel):
    """Request body for updating a tag (all fields optional)."""

    name: str | None = Field(None, min_length=1, max_length=50)


class TagRead(BaseModel):
    """Response body for a tag."""

    id: int
    name: str
    created_at: datetime

    model_config = {"from_attributes": True}
