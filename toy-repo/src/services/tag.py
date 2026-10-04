from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.exceptions import ConflictError, NotFoundError
from src.models.tag import Tag
from src.schemas.tag import TagCreate, TagUpdate


async def create_tag(session: AsyncSession, data: TagCreate) -> Tag:
    existing = await session.execute(select(Tag).where(Tag.name == data.name))
    if existing.scalar_one_or_none() is not None:
        raise ConflictError(f"Tag '{data.name}' already exists")
    tag = Tag(name=data.name)
    session.add(tag)
    await session.flush()
    await session.refresh(tag)
    return tag


async def get_tag(session: AsyncSession, tag_id: int) -> Tag:
    result = await session.execute(select(Tag).where(Tag.id == tag_id))
    tag = result.scalar_one_or_none()
    if tag is None:
        raise NotFoundError(f"Tag {tag_id} not found")
    return tag


async def get_all(session: AsyncSession) -> list[Tag]:
    """Return all tags without pagination."""
    result = await session.execute(select(Tag))
    return list(result.scalars().all())


async def get_tags(session: AsyncSession, offset: int = 0, limit: int = 20) -> list[Tag]:
    result = await session.execute(select(Tag).offset(offset).limit(limit))
    return list(result.scalars().all())


async def update_tag(session: AsyncSession, tag_id: int, data: TagUpdate) -> Tag:
    tag = await get_tag(session, tag_id)
    update_data = data.model_dump(exclude_unset=True)
    if not update_data:
        return tag
    if "name" in update_data:
        existing = await session.execute(
            select(Tag).where(Tag.name == update_data["name"]).where(Tag.id != tag_id)
        )
        if existing.scalar_one_or_none() is not None:
            raise ConflictError(f"Tag '{update_data['name']}' already exists")
    for field, value in update_data.items():
        setattr(tag, field, value)
    await session.flush()
    await session.refresh(tag)
    return tag


async def delete_tag(session: AsyncSession, tag_id: int) -> bool:
    tag = await get_tag(session, tag_id)
    await session.delete(tag)
    await session.flush()
    return True
