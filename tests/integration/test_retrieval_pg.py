"""Exercise pgvector and Redis with fixed offline vectors in an isolated test schema."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
import redis.asyncio as redis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.api.routes import health
from src.config import settings
from src.retrieval import indexer, search
from src.retrieval.context import project_path_var
from src.retrieval.embeddings import embedding_generator
from src.storage import cache, vector
from src.tools.retrieval_ops import retrieval_search
from src.workflow.preflight import assess_retrieval

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.getenv("AGENTFORGE_TEST_RETRIEVAL") != "1",
        reason="set AGENTFORGE_TEST_RETRIEVAL=1 with disposable pgvector and Redis services",
    ),
]


def _embed(value: str) -> list[float]:
    # Give conventions and Python different scores, independently of repository.
    pair = [0.6, 0.8] if value.startswith("#") else [1.0, 0.0]
    return pair + [0.0] * (settings.EMBEDDING_DIM - 2)


@pytest.fixture
async def services(monkeypatch):
    monkeypatch.setattr(settings, "EMBEDDING_USE_SYMBOLS", False)
    scope = f"rag_{uuid4().hex}"
    engine = create_async_engine(
        settings.DATABASE_URL, connect_args={"server_settings": {"search_path": scope + ",public"}}
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    for module in (vector, indexer, search, health):
        monkeypatch.setattr(module, "async_session_factory", factory)
    monkeypatch.setattr(cache, "CACHE_NAMESPACE", scope)
    monkeypatch.setattr(cache, "_redis", client)
    monkeypatch.setattr(embedding_generator, "get_dimension", lambda: settings.EMBEDDING_DIM)
    monkeypatch.setattr(embedding_generator, "generate_embeddings", lambda texts: [_embed(t) for t in texts])
    monkeypatch.setattr(embedding_generator, "generate_embedding", Mock(side_effect=_embed))
    try:
        await client.ping()
        async with engine.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {scope}"))
        await vector.init_vector_tables()
        yield factory
    finally:
        try:
            async with engine.begin() as conn:
                await conn.execute(text(f"DROP SCHEMA IF EXISTS {scope} CASCADE"))
            async for key in client.scan_iter(match=f"{scope}:*"):
                await client.delete(key)
        finally:
            await client.aclose()
            await engine.dispose()


def _repo(root: Path, name: str) -> Path:
    repo = root / name
    repo.mkdir()
    (repo / "app.py").write_text(f"def {name}_function():\n    return 42\n", encoding="utf-8")
    (repo / "CONVENTIONS.md").write_text(f"# {name} rules\n{name} style", encoding="utf-8")
    return repo


async def _hits(repo: Path) -> list[str]:
    token = project_path_var.set(str(repo))
    try:
        return [row["chunk_name"] for row in await retrieval_search("find a function")]
    finally:
        project_path_var.reset(token)


async def test_project_isolation_and_hit_ranking(services, tmp_path, monkeypatch):
    first, second = _repo(tmp_path, "first"), _repo(tmp_path, "second")
    assert await assess_retrieval(str(first)) == []
    assert await indexer.index_all(str(second)) == {"code_chunks": 1, "conventions": 1}
    assert await _hits(first) == ["first_function", "first rules"]
    assert await _hits(second) == ["second_function", "second rules"]
    monkeypatch.setattr(settings, "TOY_REPO_PATH", str(first))
    top = await search.search("find a function", top_k=1)
    assert len(top) == 1 and top[0]["chunk_name"] == "first_function"
    async with services() as session:
        rows = await vector.search_similar(session, "code_embeddings", _embed("test"), project_path=str(first))
    assert rows[0]["metadata"]["lineno"] == 1
    assert rows[0]["similarity"] == pytest.approx(1.0)


async def test_rebuild_invalidates_hits_and_misses_with_redis_offline(services, tmp_path, monkeypatch):
    repo = _repo(tmp_path, "original")
    path = str(repo)
    await indexer.index_all(path)
    assert await _hits(repo) == ["original_function", "original rules"]
    assert await _hits(repo) == ["original_function", "original rules"]
    assert embedding_generator.generate_embedding.call_count == 1
    async with services() as session:
        old = await vector.project_revision(session, path)
    key = cache.retrieval_cache_key("find a function", top_k=5, project_path=path, revision=old)
    assert 0 < await (await cache.get_redis()).ttl(key) <= cache.RETRIEVAL_TTL_SECONDS

    with monkeypatch.context() as offline:
        async def down():
            raise ConnectionError("offline")

        offline.setattr(cache, "get_redis", down)
        (repo / "app.py").write_text("def updated_function(): pass", encoding="utf-8")
        assert await indexer.index_directory(path) == 1
        assert await _hits(repo) == ["updated_function", "original rules"]
    assert await _hits(repo) == ["updated_function", "original rules"]
    assert await (await cache.get_redis()).exists(key)  # old key still lives, but is unreachable

    (repo / "app.py").unlink()
    assert await indexer.index_directory(path) == 0
    assert await _hits(repo) == ["original rules"]
    (repo / "CONVENTIONS.md").unlink()
    assert await indexer.index_conventions(path) == 0
    assert await search.search("find a function", project_path=path) == []
    async with services() as session:
        for table in vector.ALLOWED_EMBEDDING_TABLES:
            assert await session.scalar(text(f"SELECT count(*) FROM {table}")) == 0
    (repo / "CONVENTIONS.md").write_text("# Restored", encoding="utf-8")
    assert await indexer.index_conventions(path) == 1
    assert await _hits(repo) == ["Restored"]


async def test_failed_rebuild_rolls_back_both_collections_and_revision(services, tmp_path, monkeypatch):
    repo = _repo(tmp_path, "original")
    await indexer.index_all(str(repo))
    async with services() as session:
        before = await vector.project_revision(session, str(repo))
    (repo / "app.py").write_text("def replacement(): pass", encoding="utf-8")
    (repo / "CONVENTIONS.md").write_text("# Replacement", encoding="utf-8")
    monkeypatch.setattr(embedding_generator, "generate_embeddings", lambda texts: [_embed(texts[0]), [0.1]])
    with pytest.raises(ValueError, match="Embedding dim"):
        await indexer.index_all(str(repo))
    async with services() as session:
        assert await vector.project_revision(session, str(repo)) == before
    assert await _hits(repo) == ["original_function", "original rules"]
    assert [note["code"] for note in await assess_retrieval(str(repo))] == ["retrieval_unavailable"]


async def test_concurrent_rebuilds_do_not_duplicate_rows(services, tmp_path):
    repo = _repo(tmp_path, "parallel")
    await asyncio.gather(*(indexer.index_all(str(repo)) for _ in range(4)))
    assert await _hits(repo) == ["parallel_function", "parallel rules"]


async def test_switching_embedding_profile_requires_a_full_rebuild(services, tmp_path, monkeypatch):
    root = _repo(tmp_path, "profile")
    await indexer.index_all(str(root))
    assert len(await _hits(root)) == 2
    monkeypatch.setattr(settings, "EMBEDDING_USE_SYMBOLS", True)
    assert await search.search("find a function", project_path=str(root)) == []
    with pytest.raises(ValueError, match="index_all"):
        await indexer.index_directory(str(root))
    await indexer.index_all(str(root))
    assert await _hits(root) == ["profile_function", "profile rules"]
    monkeypatch.setattr(settings, "EMBEDDING_MODEL", "a-different-model")
    assert await search.search("find a function", project_path=str(root)) == []


async def test_unchanged_snapshot_reuses_vectors_but_detects_edits_and_missing_rows(services, tmp_path, monkeypatch):
    repo = _repo(tmp_path, "stable")
    embed = Mock(wraps=embedding_generator.generate_embeddings)
    monkeypatch.setattr(embedding_generator, "generate_embeddings", embed)
    expected = {"code_chunks": 1, "conventions": 1}
    for _ in range(2):
        assert await indexer.index_all(str(repo)) == expected
        assert len(await _hits(repo)) == 2
    assert embed.call_count == 1
    assert embedding_generator.generate_embedding.call_count == 1
    async with services.begin() as session:
        await vector.delete_by_project_path(session, str(repo))
    assert await indexer.index_all(str(repo)) == expected
    assert embed.call_count == 2
    (repo / "CONVENTIONS.md").write_text("# New rule", encoding="utf-8")
    assert await indexer.index_all(str(repo)) == expected
    assert embed.call_count == 3
    assert await _hits(repo) == ["stable_function", "New rule"]


async def test_private_indexes_have_no_redis_copy_and_recovery_only_cleans_owned_uploads(
    services, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    uploads = tmp_path / ".agentforge" / "intake"
    uploads.mkdir(parents=True)
    own = _repo(uploads, "a" * 32)
    other = _repo(uploads, "b" * 32)
    shared = _repo(tmp_path, "shared")
    for root in (own, other, shared):
        await indexer.index_all(str(root))
    assert len(await _hits(own)) == 2
    client = await cache.get_redis()
    assert [key async for key in client.scan_iter(match=f"{cache.CACHE_NAMESPACE}:*")] == []
    await indexer.discard_upload_index(str(shared))
    await indexer.sweep_upload_indexes(lambda path: path in {str(own), str(shared)})
    async with services() as session:
        assert await vector.project_revision(session, str(own)) is None
        for table in vector.ALLOWED_EMBEDDING_TABLES:
            assert not await session.scalar(
                text(f"SELECT count(*) FROM {table} WHERE project_path = :path"), {"path": str(own)}
            )
    assert len(await _hits(other)) == 2
    assert await _hits(shared) == ["shared_function", "shared rules"]
    await indexer.discard_upload_index(str(other))
    assert await search.search("find a function", project_path=str(other)) == []


async def test_legacy_schema_upgrade_and_health(services, tmp_path, monkeypatch):
    # Simulate an old installation which cannot identify the owner of its rules.
    async with services.begin() as session:
        await session.execute(text("ALTER TABLE best_practice_embeddings DROP COLUMN project_path"))
        await session.execute(text("""
            INSERT INTO best_practice_embeddings (category, title, content, embedding)
            VALUES ('architecture', 'old', 'legacy rules', CAST(:embedding AS vector))
        """), {"embedding": str(_embed("old"))})
    app = FastAPI()
    app.include_router(health.router)
    app.state.retrieval_ready = True
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://health") as client:
        async def check():
            return (await client.get("/api/v1/health")).raise_for_status().json()

        assert await check() == {
            "status": "degraded", "postgres": True, "redis": True, "retrieval": "unavailable",
        }
        await vector.init_vector_tables()
        await vector.init_vector_tables()
        repo = _repo(tmp_path, "new")
        await indexer.index_all(str(repo))
        assert await _hits(repo) == ["new_function", "new rules"]
        assert (await check())["retrieval"] == "available"
        app.state.retrieval_ready = False
        assert (await check())["retrieval"] == "unavailable"
        app.state.retrieval_ready = True
        monkeypatch.setattr(settings, "EMBEDDING_DIM", settings.EMBEDDING_DIM + 1)
        assert (await check())["retrieval"] == "unavailable"
