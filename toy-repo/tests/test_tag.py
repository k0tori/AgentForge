from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_create_tag(client: AsyncClient) -> None:
    resp = await client.post("/api/v1/tags/", json={"name": "python"})
    assert resp.status_code == 201
    data = resp.json()
    assert data["name"] == "python"
    assert "id" in data
    assert "created_at" in data


@pytest.mark.asyncio
async def test_create_tag_duplicate_name(client: AsyncClient) -> None:
    await client.post("/api/v1/tags/", json={"name": "python"})
    resp = await client.post("/api/v1/tags/", json={"name": "python"})
    assert resp.status_code == 409
    assert "already exists" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_get_tag(client: AsyncClient) -> None:
    create_resp = await client.post("/api/v1/tags/", json={"name": "async"})
    tag_id = create_resp.json()["id"]
    resp = await client.get(f"/api/v1/tags/{tag_id}")
    assert resp.status_code == 200
    assert resp.json()["name"] == "async"


@pytest.mark.asyncio
async def test_get_tag_not_found(client: AsyncClient) -> None:
    resp = await client.get("/api/v1/tags/99999")
    assert resp.status_code == 404
    assert "not found" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_list_tags(client: AsyncClient) -> None:
    await client.post("/api/v1/tags/", json={"name": "fastapi"})
    await client.post("/api/v1/tags/", json={"name": "pydantic"})
    resp = await client.get("/api/v1/tags/")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) >= 2


@pytest.mark.asyncio
async def test_update_tag(client: AsyncClient) -> None:
    create_resp = await client.post("/api/v1/tags/", json={"name": "oldname"})
    tag_id = create_resp.json()["id"]
    resp = await client.put(f"/api/v1/tags/{tag_id}", json={"name": "newname"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "newname"


@pytest.mark.asyncio
async def test_update_tag_not_found(client: AsyncClient) -> None:
    resp = await client.put("/api/v1/tags/99999", json={"name": "ghost"})
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_tag_duplicate_name(client: AsyncClient) -> None:
    await client.post("/api/v1/tags/", json={"name": "existing"})
    create_resp = await client.post("/api/v1/tags/", json={"name": "toupdate"})
    tag_id = create_resp.json()["id"]
    resp = await client.put(f"/api/v1/tags/{tag_id}", json={"name": "existing"})
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_delete_tag(client: AsyncClient) -> None:
    create_resp = await client.post("/api/v1/tags/", json={"name": "todelete"})
    tag_id = create_resp.json()["id"]
    resp = await client.delete(f"/api/v1/tags/{tag_id}")
    assert resp.status_code == 204
    # Verify it's gone
    get_resp = await client.get(f"/api/v1/tags/{tag_id}")
    assert get_resp.status_code == 404


@pytest.mark.asyncio
async def test_delete_tag_not_found(client: AsyncClient) -> None:
    resp = await client.delete("/api/v1/tags/99999")
    assert resp.status_code == 404
