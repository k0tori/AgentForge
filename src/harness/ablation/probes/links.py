"""Check the actual mapping and exercise independent HTTP requests for two notes."""
from __future__ import annotations

import pytest
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import configure_mappers


def test_relationship_is_bidirectional_and_uses_one_link_table():
    from src.models.note import Note
    from src.models.tag import Tag

    configure_mappers()
    table_pairs = []
    for model, other in ((Note, Tag), (Tag, Note)):
        links = [r for r in inspect(model).relationships if r.mapper.class_ is other and r.secondary is not None]
        assert len(links) == 1 and links[0].uselist
        table_pairs.append(links[0].secondary)
    assert table_pairs[0] is table_pairs[1]
    assert {fk.column.table.name for fk in table_pairs[0].foreign_keys} == {
        inspect(Note).local_table.name, inspect(Tag).local_table.name,
    }


@pytest.mark.asyncio
async def test_shared_tags_survive_detaching_from_one_note(api, owner):
    async def create(path, data):
        return (await api.post(path, json=data)).raise_for_status().json()["id"]

    async def tags(note):
        rows = (await api.get(f"notes/{note}/tags/")).raise_for_status().json()
        return sorted(row["id"] for row in rows)

    first, second = [await create("notes/", {"title": name, "owner_id": owner}) for name in ("first", "second")]
    red, blue = [await create("tags/", {"name": name}) for name in ("red", "blue")]
    for note, tag in ((first, red), (first, blue), (second, red)):
        (await api.post(f"notes/{note}/tags/{tag}")).raise_for_status()
    assert await tags(first) == sorted([red, blue])
    assert await tags(second) == [red]
    (await api.delete(f"notes/{first}/tags/{red}")).raise_for_status()
    assert await tags(first) == [blue]
    assert await tags(second) == [red]
    assert (await api.get(f"tags/{red}")).raise_for_status().json()["name"] == "red"


@pytest.mark.asyncio
async def test_deleting_a_resource_removes_only_its_link_rows(api, database, owner):
    from src.models.note import Note
    from src.models.tag import Tag

    links = next(r.secondary for r in inspect(Note).relationships if r.mapper.class_ is Tag and r.secondary is not None)

    async def count_links():
        async with database() as session:
            return await session.scalar(select(func.count()).select_from(links))

    note = (await api.post("notes/", json={"title": "cascade", "owner_id": owner})).raise_for_status().json()["id"]
    tags = []
    for name in ("remove", "keep"):
        tag = (await api.post("tags/", json={"name": name})).raise_for_status().json()["id"]
        (await api.post(f"notes/{note}/tags/{tag}")).raise_for_status()
        tags.append(tag)
    assert await count_links() == 2
    (await api.delete(f"tags/{tags[0]}")).raise_for_status()
    assert await count_links() == 1
    assert [row["id"] for row in (await api.get(f"notes/{note}/tags/")).raise_for_status().json()] == [tags[1]]
    (await api.delete(f"notes/{note}")).raise_for_status()
    assert await count_links() == 0
    assert (await api.get(f"tags/{tags[1]}")).raise_for_status().json()["name"] == "keep"
