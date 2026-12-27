"""Tests for the Redis cache key design and failure fallback.

The cache used to take caller-built raw keys (`retrieval:cache:{hash}`
hashed in the retrieval module, `task:{id}:state` ad hoc) with failure
handling duplicated at each call site, and the README listed "no key
design" as unimplemented. `src/storage/cache.py` now owns the whole
design:

- every key is namespaced and versioned (`agentforge:v1:...`), where the
  version exists so an incompatible value shape expires instead of being
  misread;
- every key carries a TTL matched to the design-doc patterns (task state
  24h, retrieval 30min), and `cache_set` refuses a non-positive TTL;
- a dead Redis degrades to a miss inside the cache layer, so callers do
  not wrap calls in try/except anymore.

These tests use an in-memory fake client — no Redis server required.
"""

from __future__ import annotations

import pytest

import src.storage.cache as cache


class _FakeRedis:
    """Minimal async Redis stand-in recording keys and TTLs."""

    def __init__(self, *, fail: bool = False) -> None:
        self.store: dict[str, str] = {}
        self.ttls: dict[str, int | None] = {}
        self.fail = fail

    def _guard(self) -> None:
        if self.fail:
            raise ConnectionError("redis is down")

    async def get(self, key: str):
        self._guard()
        return self.store.get(key)

    async def set(self, key: str, value: str, ex: int | None = None):
        self._guard()
        self.store[key] = value
        self.ttls[key] = ex
        return True

    async def delete(self, key: str):
        self._guard()
        self.store.pop(key, None)

    async def aclose(self) -> None:
        pass


@pytest.fixture
def fake_redis(monkeypatch):
    fake = _FakeRedis()
    monkeypatch.setattr(cache, "_redis", fake)
    return fake


# ---------------------------------------------------------------------------
# Key design
# ---------------------------------------------------------------------------


def test_task_state_key_is_namespaced_and_versioned():
    key = cache.task_state_key("abc-123")
    assert key == f"{cache.CACHE_NAMESPACE}:v{cache.CACHE_SCHEMA_VERSION}:task:abc-123:state"
    assert key.startswith("agentforge:v1:")


def test_retrieval_cache_key_is_deterministic_and_sensitive_to_inputs():
    base = cache.retrieval_cache_key("where is note", top_k=5, project_path="/repo")
    assert base == cache.retrieval_cache_key("where is note", top_k=5, project_path="/repo")
    assert base.startswith("agentforge:v1:retrieval:cache:")
    digest = base.rsplit(":", 1)[1]
    assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)
    # Every input that changes the result must change the key.
    assert base != cache.retrieval_cache_key("where is note", top_k=3, project_path="/repo")
    assert base != cache.retrieval_cache_key("where is note", top_k=5, project_path="/other")
    assert base != cache.retrieval_cache_key("where is tag", top_k=5, project_path="/repo")
    assert base != cache.retrieval_cache_key("where is note", top_k=5, project_path="/repo", revision="v2")
    assert cache.retrieval_cache_key("5|query", top_k=3, project_path="/repo") != cache.retrieval_cache_key(
        "query", top_k=5, project_path="/repo|3"
    )


@pytest.mark.parametrize("bad", ["", "   ", "has space", "has:colon", " leading", "trailing "])
def test_task_state_key_rejects_structurally_unsafe_ids(bad):
    with pytest.raises(ValueError):
        cache.task_state_key(bad)


def test_ttl_constants_match_design_doc_patterns():
    assert cache.TASK_STATE_TTL_SECONDS == 24 * 3600
    assert cache.RETRIEVAL_TTL_SECONDS == 30 * 60
    assert cache.DEFAULT_TTL_SECONDS == 3600


# ---------------------------------------------------------------------------
# Round trips through the helpers
# ---------------------------------------------------------------------------


async def test_task_state_round_trip_with_ttl(fake_redis):
    await cache.set_task_state("task-1", {"status": "running"})
    key = cache.task_state_key("task-1")
    assert fake_redis.ttls[key] == cache.TASK_STATE_TTL_SECONDS
    assert await cache.get_task_state("task-1") == {"status": "running"}
    assert await cache.get_task_state("missing") is None


async def test_retrieval_round_trip_with_ttl(fake_redis):
    results = [{"id": "1", "content": "chunk", "similarity": 0.9}]
    await cache.set_retrieval_cache(
        "where is note", results, top_k=5, project_path="/repo"
    )
    key = cache.retrieval_cache_key("where is note", top_k=5, project_path="/repo")
    assert fake_redis.ttls[key] == cache.RETRIEVAL_TTL_SECONDS
    hit = await cache.get_retrieval_cache("where is note", top_k=5, project_path="/repo")
    assert hit == results
    # A different depth is a different entry, not a false hit.
    miss = await cache.get_retrieval_cache("where is note", top_k=3, project_path="/repo")
    assert miss is None


async def test_cache_set_rejects_non_positive_ttl(fake_redis):
    for bad_ttl in (0, -5, None):
        with pytest.raises(ValueError):
            await cache.cache_set("k", {"v": 1}, ttl=bad_ttl)  # type: ignore[arg-type]
    assert fake_redis.store == {}


async def test_cache_delete_removes_key(fake_redis):
    await cache.cache_set("k", {"v": 1})
    await cache.cache_delete("k")
    assert await cache.cache_get("k") is None


# ---------------------------------------------------------------------------
# Failure fallback: a dead Redis is a miss, never an exception
# ---------------------------------------------------------------------------


async def test_dead_redis_degrades_to_miss(monkeypatch):
    monkeypatch.setattr(cache, "_redis", _FakeRedis(fail=True))
    assert await cache.cache_get("anything") is None
    assert await cache.get_task_state("task-1") is None
    assert await cache.get_retrieval_cache("q", top_k=5, project_path="/r") is None
    # Writes and deletes are no-ops, not exceptions.
    await cache.cache_set("k", {"v": 1})
    await cache.set_task_state("task-1", {"status": "x"})
    await cache.set_retrieval_cache("q", [], top_k=5, project_path="/r")
    await cache.cache_delete("k")


async def test_corrupted_cached_value_is_a_miss(fake_redis):
    fake_redis.store["agentforge:v1:task:t1:state"] = "this is not json{"
    assert await cache.get_task_state("t1") is None
