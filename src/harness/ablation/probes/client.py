"""Copied into an isolated checkout as conftest.py after generation."""
from __future__ import annotations

import uuid

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlmodel import SQLModel


@pytest_asyncio.fixture
async def database():
    # Register the actual application models before creating the tables.
    import src.main  # noqa: F401

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as db:
            await db.run_sync(SQLModel.metadata.create_all)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def api(database):
    from src.database import get_db

    from src.main import app

    async def transaction():
        # Fresh sessions prevent in-memory ORM state from hiding missing writes.
        async with database() as session:
            yield session
            await session.commit()

    try:
        app.dependency_overrides[get_db] = transaction
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test/api/v1/", follow_redirects=True,
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest_asyncio.fixture
async def owner(api):
    name = f"owner_{uuid.uuid4().hex[:8]}"
    response = await api.post("users/", json={
        "username": name, "email": f"{name}@example.com", "password": uuid.uuid4().hex,
    })
    return response.raise_for_status().json()["id"]
