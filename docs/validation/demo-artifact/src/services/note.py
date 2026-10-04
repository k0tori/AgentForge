from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from src.exceptions import NotFoundError, ValidationError
from src.models.note import Note
from src.models.tag import Tag
from src.models.user import User
from src.schemas.note import NoteCreate, NoteUpdate


async def _resolve_tags(session: AsyncSession, tag_ids: list[int]) -> list[Tag]:
    """Load tags by id, preserving order and rejecting unknown identifiers."""
    unique_ids = list(dict.fromkeys(tag_ids))
    if not unique_ids:
        return []
    result = await session.execute(select(Tag).where(Tag.id.in_(unique_ids)))
    tags = list(result.scalars().all())
    found = {tag.id for tag in tags}
    missing = [tag_id for tag_id in unique_ids if tag_id not in found]
    if missing:
        raise ValidationError(f"Tags not found: {missing}")
    order = {tag_id: index for index, tag_id in enumerate(unique_ids)}
    tags.sort(key=lambda tag: order[tag.id])
    return tags


async def _load_note_with_tags(session: AsyncSession, note_id: uuid.UUID) -> Note | None:
    """Fetch a note together with its tags (eager loaded to stay async-safe)."""
    result = await session.execute(
        select(Note).options(selectinload(Note.tags)).where(Note.id == note_id)
    )
    return result.scalar_one_or_none()


async def create_note(session: AsyncSession, data: NoteCreate) -> Note:
    """Create a note, attaching the requested tags in a single operation."""
    owner = await session.execute(select(User).where(User.id == data.owner_id))
    if owner.scalar_one_or_none() is None:
        raise ValidationError(f"User {data.owner_id} does not exist")
    tags = await _resolve_tags(session, data.tag_ids)
    note = Note(title=data.title, content=data.content, owner_id=data.owner_id)
    note.tags = tags
    session.add(note)
    await session.flush()
    loaded = await _load_note_with_tags(session, note.id)
    if loaded is None:  # pragma: no cover - the note was just flushed
        raise NotFoundError(f"Note {note.id} not found")
    return loaded


async def get_note(session: AsyncSession, note_id: uuid.UUID) -> Note:
    """Fetch a single note together with its tags."""
    note = await _load_note_with_tags(session, note_id)
    if note is None:
        raise NotFoundError(f"Note {note_id} not found")
    return note


async def get_notes(session: AsyncSession, offset: int = 0, limit: int = 20) -> list[Note]:
    """List notes (with their tags) using pagination."""
    result = await session.execute(
        select(Note).options(selectinload(Note.tags)).offset(offset).limit(limit)
    )
    return list(result.scalars().all())


async def update_note(session: AsyncSession, note_id: uuid.UUID, data: NoteUpdate) -> Note:
    """Update a note and, when provided, replace its tag associations."""
    note = await get_note(session, note_id)
    update_data = data.model_dump(exclude_unset=True)
    tag_ids = update_data.pop("tag_ids", None)
    if not update_data and tag_ids is None:
        return note
    for field, value in update_data.items():
        setattr(note, field, value)
    if tag_ids is not None:
        note.tags = await _resolve_tags(session, tag_ids)
    await session.flush()
    loaded = await _load_note_with_tags(session, note_id)
    if loaded is None:  # pragma: no cover - the note exists
        raise NotFoundError(f"Note {note_id} not found")
    return loaded


async def delete_note(session: AsyncSession, note_id: uuid.UUID) -> None:
    """Delete a note and its tag associations."""
    note = await get_note(session, note_id)
    await session.delete(note)
    await session.flush()
