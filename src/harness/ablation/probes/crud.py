"""Independent Tag checks, installed only in the verification workspace."""
from __future__ import annotations

import uuid

import pytest


@pytest.mark.asyncio
async def test_tag_crud_round_trip(api):
    name = f"one-{uuid.uuid4().hex[:8]}"
    created = (await api.post("tags/", json={"name": name})).raise_for_status().json()
    assert created["name"] == name
    url = f"tags/{created['id']}"
    assert (await api.get(url)).raise_for_status().json()["name"] == name
    records = (await api.get("tags/")).raise_for_status().json()
    assert any(row["id"] == created["id"] for row in records)
    (await api.put(url, json={"name": "renamed"})).raise_for_status()
    assert (await api.get(url)).raise_for_status().json()["name"] == "renamed"
    (await api.delete(url)).raise_for_status()
    assert (await api.get(url)).status_code == 404


@pytest.mark.asyncio
async def test_tag_name_validation_and_uniqueness(api):
    assert (await api.post("tags/", json={"name": ""})).status_code in {400, 422}
    body = {"name": f"unique-{uuid.uuid4().hex[:8]}"}
    (await api.post("tags/", json=body)).raise_for_status()
    assert (await api.post("tags/", json=body)).status_code == 409
    assert len((await api.get("tags/")).raise_for_status().json()) == 1
