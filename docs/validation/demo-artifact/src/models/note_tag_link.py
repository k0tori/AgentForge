import uuid

from sqlmodel import Field, SQLModel


class NoteTagLink(SQLModel, table=True):
    """Link table for the many-to-many association between notes and tags."""

    __tablename__ = "note_tags"

    note_id: uuid.UUID = Field(foreign_key="notes.id", primary_key=True)
    tag_id: int = Field(foreign_key="tags.id", primary_key=True)
