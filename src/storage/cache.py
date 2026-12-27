"""Redis cache layer: key design, TTL policy, and failure fallback.

Redis here is a *cache*, never a source of truth: task state lives in
SQLite/PostgreSQL and retrieval results can always be recomputed. That one
fact drives every rule in this module.

Key design
----------
Every key is ``agentforge:v{VERSION}:<pattern>``:

============================  ============================  ==========
Pattern                       Purpose                       TTL
============================  ============================  ==========
``task:{task_id}:state``      task state snapshot           24h
``retrieval:cache:{sha256}``  query, depth, project,        30min
                              index revision (hashed)
============================  ============================  ==========

The design doc (12.3) also reserves ``task:{id}:context`` (1h) and
``session:{id}:history`` (2h); those patterns have no caller yet and get
builders when a caller appears — a key pattern without a writer is not a
feature. Bump ``CACHE_SCHEMA_VERSION`` when a value's JSON shape changes
incompatibly: old keys then expire by TTL instead of being misread, which
is safe precisely because nothing here is authoritative.

TTL / eviction semantics
------------------------
* Every key written through this module carries a TTL (`cache_set`
  rejects ``ttl <= 0``), so growth is bounded by expiry even if the
  server never evicts.
* Server-side, the Compose deployment runs ``allkeys-lru`` with a memory
  cap (see ``docker-compose.yml``): under memory pressure the least
  recently used *cache* keys go first, which is correct for a layer whose
  misses are always recomputable. Do not point this module at a Redis
  that holds authoritative data under a different policy.

Failure fallback
----------------
A dead Redis must degrade to "cache miss", never to a failed request:
`cache_get` returns ``None`` and `cache_set`/`cache_delete` become no-ops
when Redis is unreachable or a stored value fails to decode. The failure
is logged at debug level (a dead cache on every step of a long run should
not spam warnings). Callers therefore do not wrap cache calls in
try/except — that policy lives here, in one place.
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

import redis.asyncio as redis

from src.config import settings

logger = logging.getLogger(__name__)

_redis: redis.Redis | None = None

#: Key namespace and schema version. Bump the version on incompatible
#: value-shape changes; stale keys expire by TTL.
CACHE_NAMESPACE = "agentforge"
CACHE_SCHEMA_VERSION = 1

#: TTLs in seconds. The first two implement the design doc 12.3 patterns
#: that have callers; the default applies to generic `cache_set` calls.
DEFAULT_TTL_SECONDS = 3600
TASK_STATE_TTL_SECONDS = 24 * 3600
RETRIEVAL_TTL_SECONDS = 30 * 60


def _prefix() -> str:
    return f"{CACHE_NAMESPACE}:v{CACHE_SCHEMA_VERSION}"


def _validate_segment(value: str, name: str) -> str:
    """Reject segment values that would corrupt the key structure."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if value != value.strip() or any(ch.isspace() for ch in value) or ":" in value:
        raise ValueError(f"{name} must not contain whitespace or ':' separators: {value!r}")
    return value


def task_state_key(task_id: str) -> str:
    """Redis key for a task state snapshot (design doc 12.3: 24h TTL)."""
    return f"{_prefix()}:task:{_validate_segment(task_id, 'task_id')}:state"


def retrieval_cache_key(query: str, *, top_k: int, project_path: str | None, revision: str = "") -> str:
    """Redis key for a retrieval result set.

    The revision comes from PostgreSQL. Rebuilding while Redis is offline
    must invalidate old entries too. JSON preserves field boundaries.
    """
    digest = hashlib.sha256(
        json.dumps([project_path, revision, top_k, query], separators=(",", ":")).encode()
    ).hexdigest()
    return f"{_prefix()}:retrieval:cache:{digest}"


async def get_redis() -> redis.Redis:
    """Get or create the Redis client singleton."""
    global _redis
    if _redis is None:
        _redis = redis.from_url(
            settings.REDIS_URL,
            decode_responses=True,
            socket_connect_timeout=5,
            socket_timeout=5,
        )
    return _redis


async def close_redis() -> None:
    """Close the Redis connection."""
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


async def cache_get(key: str) -> Any | None:
    """Get a deserialized JSON value, or None on miss *or Redis failure*."""
    try:
        r = await get_redis()
        val = await r.get(key)
    except Exception:
        logger.debug("Redis cache get failed for key %s; treating as miss", key, exc_info=True)
        return None
    if val is None:
        return None
    try:
        return json.loads(val)
    except (json.JSONDecodeError, TypeError):
        # A corrupted/foreign value under our key is a miss, not a crash:
        # recomputing it is always possible.
        logger.debug("Redis cache value for key %s is not valid JSON; treating as miss", key)
        return None


async def cache_set(key: str, value: Any, ttl: int = DEFAULT_TTL_SECONDS) -> None:
    """Set a JSON-serialized value with a mandatory positive TTL.

    Raises ValueError for a non-positive TTL (a bug in the caller, which
    must surface in tests) but swallows Redis failures (an outage, which
    must degrade to a cache miss on the next read).
    """
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
        raise ValueError(f"cache TTL must be a positive int of seconds, got {ttl!r}")
    try:
        r = await get_redis()
        await r.set(key, json.dumps(value), ex=ttl)
    except Exception:
        logger.debug("Redis cache set failed for key %s; skipping", key, exc_info=True)


async def cache_delete(key: str) -> None:
    """Delete a key. Redis failures are swallowed (best-effort eviction)."""
    try:
        r = await get_redis()
        await r.delete(key)
    except Exception:
        logger.debug("Redis cache delete failed for key %s; skipping", key, exc_info=True)


async def get_task_state(task_id: str) -> dict | None:
    """Get task state from cache (TTL 24h)."""
    return await cache_get(task_state_key(task_id))


async def set_task_state(task_id: str, state: dict) -> None:
    """Set task state in cache (TTL 24h)."""
    await cache_set(task_state_key(task_id), state, ttl=TASK_STATE_TTL_SECONDS)


async def get_retrieval_cache(
    query: str, *, top_k: int, project_path: str | None, revision: str = ""
) -> list[dict] | None:
    """Get cached retrieval results for a query (TTL 30min)."""
    return await cache_get(retrieval_cache_key(query, top_k=top_k, project_path=project_path, revision=revision))


async def set_retrieval_cache(
    query: str,
    results: list[dict],
    *,
    top_k: int,
    project_path: str | None,
    revision: str = "",
) -> None:
    """Cache retrieval results for a query (TTL 30min)."""
    await cache_set(
        retrieval_cache_key(query, top_k=top_k, project_path=project_path, revision=revision),
        results,
        ttl=RETRIEVAL_TTL_SECONDS,
    )
