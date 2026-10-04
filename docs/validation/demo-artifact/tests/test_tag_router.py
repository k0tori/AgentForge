from __future__ import annotations

from httpx import AsyncClient


async def test_create_tag_returns_201_with_camel_case(client: AsyncClient) -> None:
    response = await client.post("/api/v1/tags/", json={"name": "work"})
    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "work"
    assert body["id"] is not None
    # camelCase JSON field names (snake_case must not leak)
    assert "createdAt" in body
    assert "created_at" not in body


async def test_get_tag_returns_200(client: AsyncClient) -> None:
    created = (await client.post("/api/v1/tags/", json={"name": "work"})).json()
    response = await client.get(f"/api/v1/tags/{created['id']}")
    assert response.status_code == 200
    assert response.json()["name"] == "work"


async def test_list_tags_returns_200(client: AsyncClient) -> None:
    await client.post("/api/v1/tags/", json={"name": "work"})
    await client.post("/api/v1/tags/", json={"name": "personal"})
    response = await client.get("/api/v1/tags/")
    assert response.status_code == 200
    assert [tag["name"] for tag in response.json()] == ["personal", "work"]


async def test_update_tag_returns_200(client: AsyncClient) -> None:
    created = (await client.post("/api/v1/tags/", json={"name": "work"})).json()
    response = await client.put(f"/api/v1/tags/{created['id']}", json={"name": "office"})
    assert response.status_code == 200
    assert response.json()["name"] == "office"


async def test_delete_tag_returns_204(client: AsyncClient) -> None:
    created = (await client.post("/api/v1/tags/", json={"name": "work"})).json()
    response = await client.delete(f"/api/v1/tags/{created['id']}")
    assert response.status_code == 204
    assert (await client.get(f"/api/v1/tags/{created['id']}")).status_code == 404


async def test_get_missing_tag_returns_404(client: AsyncClient) -> None:
    response = await client.get("/api/v1/tags/9999")
    assert response.status_code == 404


async def test_create_duplicate_tag_returns_409(client: AsyncClient) -> None:
    await client.post("/api/v1/tags/", json={"name": "work"})
    response = await client.post("/api/v1/tags/", json={"name": "work"})
    assert response.status_code == 409
