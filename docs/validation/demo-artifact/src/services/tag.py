from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.exceptions import ConflictError, NotFoundError
from src.models.tag import Tag
from src.schemas.tag import TagCreate, TagUpdate


async def create_tag(session: AsyncSession, data: TagCreate) -> Tag:
    """Create a new tag. Raises ConflictError if the name is already taken."""
    existing = await session.execute(select(Tag).where(Tag.name == data.name))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(f"Tag '{data.name}' already exists")
    tag = Tag(name=data.name)
    session.add(tag)
    await session.flush()
    await session.refresh(tag)
    return tag


async def get_tag(session: AsyncSession, tag_id: int) -> Tag:
    """Fetch a single tag by id. Raises NotFoundError if it does not exist."""
    result = await session.execute(select(Tag).where(Tag.id == tag_id))
    tag = result.scalar_one_or_none()
    if tag is None:
        raise NotFoundError(f"Tag {tag_id} not found")
    return tag


async def get_tags(session: AsyncSession, offset: int = 0, limit: int = 20) -> list[Tag]:
    """List tags with pagination, ordered by name."""
    result = await session.execute(select(Tag).order_by(Tag.name).offset(offset).limit(limit))
    return list(result.scalars().all())


async def list_tags(session: AsyncSession, offset: int = 0, limit: int = 20) -> list[Tag]:
    """Alias of :func:`get_tags` provided for callers that prefer list_* naming."""
    return await get_tags(session, offset=offset, limit=limit)


async def update_tag(session: AsyncSession, tag_id: int, data: TagUpdate) -> Tag:
    """Update a tag. Raises NotFoundError / ConflictError on missing tag / duplicate name."""
    tag = await get_tag(session, tag_id)
    update_data = data.model_dump(exclude_unset=True)
    if not update_data:
        return tag
    new_name = update_data.get("name")
    if new_name is not None and new_name != tag.name:
        existing = await session.execute(
            select(Tag).where(Tag.name == new_name).where(Tag.id != tag_id)
        )
        if existing.scalar_one_or_none() is not None:
            raise ConflictError(f"Tag '{new_name}' already exists")
    for field, value in update_data.items():
        setattr(tag, field, value)
    await session.flush()
    await session.refresh(tag)
    return tag


async def delete_tag(session: AsyncSession, tag_id: int) -> None:
    """Delete a tag. Raises NotFoundError if it does not exist."""
    tag = await get_tag(session, tag_id)
    await session.delete(tag)
    await session.flush()
