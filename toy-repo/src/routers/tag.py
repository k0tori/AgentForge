from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from src.database import get_db
from src.schemas.tag import TagCreate, TagRead, TagUpdate
from src.services import tag as tag_service

router = APIRouter(prefix="/tags", tags=["tags"])


@router.post("/", response_model=TagRead, status_code=201)
async def create_tag(data: TagCreate, db: Annotated[AsyncSession, Depends(get_db)]) -> TagRead:
    tag = await tag_service.create_tag(db, data)
    return TagRead.model_validate(tag)


@router.get("/{tag_id}", response_model=TagRead)
async def get_tag(tag_id: int, db: Annotated[AsyncSession, Depends(get_db)]) -> TagRead:
    tag = await tag_service.get_tag(db, tag_id)
    return TagRead.model_validate(tag)


@router.get("/", response_model=list[TagRead])
async def list_tags(
    db: Annotated[AsyncSession, Depends(get_db)],
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> list[TagRead]:
    tags = await tag_service.get_tags(db, offset=offset, limit=limit)
    return [TagRead.model_validate(t) for t in tags]


@router.put("/{tag_id}", response_model=TagRead)
async def update_tag(
    tag_id: int, data: TagUpdate, db: Annotated[AsyncSession, Depends(get_db)]
) -> TagRead:
    tag = await tag_service.update_tag(db, tag_id, data)
    return TagRead.model_validate(tag)


@router.delete("/{tag_id}", status_code=204)
async def delete_tag(tag_id: int, db: Annotated[AsyncSession, Depends(get_db)]) -> None:
    await tag_service.delete_tag(db, tag_id)
