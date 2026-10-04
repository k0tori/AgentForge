from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient


async def _create_user(client: AsyncClient) -> str:
    resp = await client.post(
        "/api/v1/users/",
        json={
            "username": f"owner_{uuid.uuid4().hex[:8]}",
            "email": f"owner_{uuid.uuid4().hex[:8]}@example.com",
            "password": "password123",
        },
    )
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_tag(client: AsyncClient, name: str) -> int:
    resp = await client.post("/api/v1/tags/", json={"name": name})
    assert resp.status_code == 201
    return resp.json()["id"]


async def _create_note(
    client: AsyncClient,
    owner_id: str,
    tag_ids: list[int] | None = None,
) -> dict:
    payload: dict = {"title": "Tagged Note", "content": "body", "owner_id": owner_id}
    if tag_ids is not None:
        payload["tag_ids"] = tag_ids
    resp = await client.post("/api/v1/notes/", json=payload)
    assert resp.status_code == 201
    return resp.json()


@pytest.mark.parametrize("tag_names", [["work"], ["work", "personal"], ["a", "b", "c"]])
async def test_create_note_attaches_tags(client: AsyncClient, tag_names: list[str]) -> None:
    owner_id = await _create_user(client)
    tag_ids = [await _create_tag(client, name) for name in tag_names]

    body = await _create_note(client, owner_id, tag_ids)

    assert {tag["id"] for tag in body["tags"]} == set(tag_ids)
    assert sorted(tag["name"] for tag in body["tags"]) == sorted(tag_names)


async def test_create_note_without_tags_returns_empty_list(client: AsyncClient) -> None:
    owner_id = await _create_user(client)

    body = await _create_note(client, owner_id)

    assert body["tags"] == []


async def test_create_note_with_unknown_tag_returns_422(client: AsyncClient) -> None:
    owner_id = await _create_user(client)

    resp = await client.post(
        "/api/v1/notes/",
        json={"title": "Bad", "content": "", "owner_id": owner_id, "tag_ids": [999999]},
    )

    assert resp.status_code == 422


async def test_get_note_includes_tags(client: AsyncClient) -> None:
    owner_id = await _create_user(client)
    tag_id = await _create_tag(client, "work")
    note_id = (await _create_note(client, owner_id, [tag_id]))["id"]

    resp = await client.get(f"/api/v1/notes/{note_id}")

    assert resp.status_code == 200
    tags = resp.json()["tags"]
    assert [tag["name"] for tag in tags] == ["work"]
    assert tags[0]["id"] == tag_id
    # nested tag data is serialized with camelCase aliases
    assert "createdAt" in tags[0]


async def test_list_notes_includes_tags(client: AsyncClient) -> None:
    owner_id = await _create_user(client)
    work_id = await _create_tag(client, "work")
    personal_id = await _create_tag(client, "personal")
    await _create_note(client, owner_id, [work_id, personal_id])

    resp = await client.get("/api/v1/notes/")

    assert resp.status_code == 200
    listed = next(note for note in resp.json() if note["owner_id"] == owner_id)
    assert {tag["name"] for tag in listed["tags"]} == {"work", "personal"}


async def test_update_note_replaces_tags(client: AsyncClient) -> None:
    owner_id = await _create_user(client)
    work_id = await _create_tag(client, "work")
    personal_id = await _create_tag(client, "personal")
    note_id = (await _create_note(client, owner_id, [work_id]))["id"]

    resp = await client.put(f"/api/v1/notes/{note_id}", json={"tag_ids": [personal_id]})

    assert resp.status_code == 200
    assert [tag["id"] for tag in resp.json()["tags"]] == [personal_id]


async def test_update_note_with_unknown_tag_returns_422(client: AsyncClient) -> None:
    owner_id = await _create_user(client)
    note_id = (await _create_note(client, owner_id))["id"]

    resp = await client.put(f"/api/v1/notes/{note_id}", json={"tag_ids": [123456]})

    assert resp.status_code == 422


async def test_delete_note_removes_associations(client: AsyncClient) -> None:
    owner_id = await _create_user(client)
    tag_id = await _create_tag(client, "work")
    note_id = (await _create_note(client, owner_id, [tag_id]))["id"]

    assert (await client.delete(f"/api/v1/notes/{note_id}")).status_code == 204
    assert (await client.get(f"/api/v1/notes/{note_id}")).status_code == 404
    # the tag itself survives the note deletion
    assert (await client.get(f"/api/v1/tags/{tag_id}")).status_code == 200
