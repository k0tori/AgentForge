import uuid
from datetime import UTC, datetime

from sqlmodel import Field, Relationship, SQLModel

from src.models.note_tag_link import NoteTagLink
from src.models.tag import Tag


class Note(SQLModel, table=True):
    """Note database model. Each note belongs to one user and may carry many tags."""

    __tablename__ = "notes"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    title: str = Field(max_length=200)
    content: str = Field(default="")
    owner_id: uuid.UUID = Field(foreign_key="users.id", index=True)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    tags: list[Tag] = Relationship(
        back_populates="notes",
        link_model=NoteTagLink,
        sa_relationship_kwargs={"lazy": "selectin"},
    )
