from __future__ import annotations

from datetime import UTC, datetime

from sqlmodel import Field, SQLModel


class Tag(SQLModel, table=True):
    """Tag database model."""

    __tablename__ = "tags"

    id: int = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True, max_length=50)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
