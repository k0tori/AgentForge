from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import SQLModel

from src.exceptions import ConflictError, NotFoundError
from src.models.tag import Tag
from src.schemas.tag import TagCreate, TagRead, TagUpdate
from src.services import tag as tag_service


@pytest.fixture
def sample_tag_data() -> dict:
    return {"name": "work"}


async def test_create_tag(db_session: AsyncSession) -> None:
    tag = await tag_service.create_tag(db_session, TagCreate(name="work"))
    assert tag.id is not None
    assert tag.name == "work"
    assert isinstance(tag, Tag)


async def test_create_tag_duplicate_name_raises_conflict(db_session: AsyncSession) -> None:
    await tag_service.create_tag(db_session, TagCreate(name="work"))
    with pytest.raises(ConflictError):
        await tag_service.create_tag(db_session, TagCreate(name="work"))


async def test_get_tag(db_session: AsyncSession) -> None:
    created = await tag_service.create_tag(db_session, TagCreate(name="work"))
    fetched = await tag_service.get_tag(db_session, created.id if created.id else 0)
    assert fetched.name == "work"


async def test_get_tag_not_found_raises_not_found(db_session: AsyncSession) -> None:
    with pytest.raises(NotFoundError):
        await tag_service.get_tag(db_session, 9999)


async def test_list_tags(db_session: AsyncSession) -> None:
    await tag_service.create_tag(db_session, TagCreate(name="work"))
    await tag_service.create_tag(db_session, TagCreate(name="personal"))
    tags = await tag_service.get_tags(db_session)
    assert [t.name for t in tags] == ["personal", "work"]
    assert await tag_service.list_tags(db_session) == tags


async def test_update_tag(db_session: AsyncSession) -> None:
    created = await tag_service.create_tag(db_session, TagCreate(name="work"))
    updated = await tag_service.update_tag(
        db_session, created.id if created.id else 0, TagUpdate(name="office")
    )
    assert updated.name == "office"


async def test_update_tag_duplicate_name_raises_conflict(db_session: AsyncSession) -> None:
    await tag_service.create_tag(db_session, TagCreate(name="work"))
    other = await tag_service.create_tag(db_session, TagCreate(name="personal"))
    with pytest.raises(ConflictError):
        await tag_service.update_tag(
            db_session, other.id if other.id else 0, TagUpdate(name="work")
        )


async def test_update_tag_not_found_raises_not_found(db_session: AsyncSession) -> None:
    with pytest.raises(NotFoundError):
        await tag_service.update_tag(db_session, 9999, TagUpdate(name="office"))


async def test_delete_tag(db_session: AsyncSession) -> None:
    created = await tag_service.create_tag(db_session, TagCreate(name="work"))
    await tag_service.delete_tag(db_session, created.id if created.id else 0)
    with pytest.raises(NotFoundError):
        await tag_service.get_tag(db_session, created.id if created.id else 0)


async def test_delete_tag_not_found_raises_not_found(db_session: AsyncSession) -> None:
    with pytest.raises(NotFoundError):
        await tag_service.delete_tag(db_session, 9999)


def test_tag_schemas_are_pure_pydantic() -> None:
    for schema in (TagCreate, TagUpdate, TagRead):
        assert issubclass(schema, object)
        assert not issubclass(schema, SQLModel)


async def test_tag_read_serialises_camel_case(db_session: AsyncSession) -> None:
    created = await tag_service.create_tag(db_session, TagCreate(name="work"))
    payload = TagRead.model_validate(created).model_dump(by_alias=True)
    assert payload == {"id": created.id, "name": "work", "createdAt": created.created_at}


def test_tag_create_accepts_camel_case_and_field_name() -> None:
    assert TagCreate.model_validate({"name": "work"}).name == "work"
    assert TagCreate.model_validate({"name": "work"}).model_dump(by_alias=True) == {"name": "work"}
