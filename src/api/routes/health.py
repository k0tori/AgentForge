from __future__ import annotations

import asyncio

import redis.asyncio as aioredis
from fastapi import APIRouter, Request
from sqlalchemy import text

from src.config import settings
from src.storage.database import async_session_factory
from src.storage.vector import check_vector_storage

router = APIRouter(tags=["health"])


@router.get("/api/v1/health")
async def health_check(request: Request) -> dict:
    """Separate basic connectivity from readiness of the optional search index."""
    result: dict = {"status": "healthy", "postgres": False, "redis": False, "retrieval": "unavailable"}

    try:
        async with asyncio.timeout(3), async_session_factory() as session:
            await session.execute(text("SELECT 1"))
            result["postgres"] = True
            await check_vector_storage(session)
        if getattr(request.app.state, "retrieval_ready", False):
            result["retrieval"] = "available"
    except Exception:
        result["status"] = "degraded"

    try:
        async with asyncio.timeout(3), aioredis.from_url(settings.REDIS_URL, decode_responses=True) as r:
            await r.ping()
        result["redis"] = True
    except Exception:
        result["status"] = "degraded"

    return result
