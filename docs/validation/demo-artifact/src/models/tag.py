from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlmodel import Field, Relationship, SQLModel

from src.models.note_tag_link import NoteTagLink

if TYPE_CHECKING:
    from src.models.note import Note


class Tag(SQLModel, table=True):
    """Tag database model. Tags are attached to notes (many-to-many)."""

    __tablename__ = "tags"

    id: int | None = Field(default=None, primary_key=True)
    name: str = Field(unique=True, index=True, max_length=50)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    notes: list["Note"] = Relationship(
        back_populates="tags",
        link_model=NoteTagLink,
        sa_relationship_kwargs={"lazy": "selectin"},
    )
