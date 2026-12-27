"""Retrieval search: embed query → pgvector search → merge results.

Searches both code_embeddings and best_practice_embeddings tables,
merges results sorted by cosine similarity.
"""
from __future__ import annotations

import asyncio
import os

from src.config import settings
from src.intake_lifecycle import is_intake_path
from src.retrieval.embeddings import embedding_generator
from src.storage.cache import get_retrieval_cache, set_retrieval_cache
from src.storage.database import async_session_factory
from src.storage.vector import project_revision, search_similar


async def _current_revision(project_path: str) -> str | None:
    async with async_session_factory() as session:
        return await project_revision(session, project_path)


async def search(query: str, top_k: int = 5, project_path: str | None = None) -> list[dict]:
    """Search code and best practices for relevant context.

    Args:
        query: Natural language search query.
        top_k: Maximum number of results to return.

    Returns:
        List of result dicts sorted by similarity (descending).
        Each dict contains: id, content, similarity, chunk_type, chunk_name,
        file_path, source_table.
    """
    if top_k <= 0:
        return []
    project_path = project_path or os.path.abspath(settings.TOY_REPO_PATH)
    revision = await _current_revision(project_path)
    if revision is None:
        return []
    # Uploaded copies have a single owner and disappear on settlement. Do
    # not leave their source text behind in a shared cache after that point.
    cacheable = not is_intake_path(project_path)
    if cacheable:
        cached = await get_retrieval_cache(query, top_k=top_k, project_path=project_path, revision=revision)
        if cached is not None:
            return cached

    query_embedding = await asyncio.to_thread(embedding_generator.generate_embedding, query)

    # A concurrent rebuild cannot mix two versions of the same repository.
    # Never hold the connection during Redis calls or embedding inference.
    async with async_session_factory() as session:
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        if await project_revision(session, project_path) != revision:
            # The project was retired or rebuilt during inference.
            return []
        code_results = await search_similar(
            session, "code_embeddings", query_embedding, top_k=top_k, project_path=project_path
        )
        practice_results = await search_similar(
            session, "best_practice_embeddings", query_embedding, top_k=top_k, project_path=project_path
        )

    # Normalize and tag results with source table.
    normalized: list[dict] = []
    for r in code_results:
        normalized.append({
            "id": r["id"],
            "content": r["content"],
            "similarity": r["similarity"],
            "chunk_type": r.get("chunk_type"),
            "chunk_name": r.get("chunk_name"),
            "file_path": r.get("file_path"),
            "source_table": "code_embeddings",
        })
    for r in practice_results:
        normalized.append({
            "id": r["id"],
            "content": r["content"],
            "similarity": r["similarity"],
            "chunk_type": "best_practice",
            "chunk_name": r.get("title"),
            "file_path": r.get("source"),
            "source_table": "best_practice_embeddings",
        })

    normalized.sort(key=lambda x: x["similarity"], reverse=True)
    results = normalized[:top_k]
    if cacheable:
        await set_retrieval_cache(query, results, top_k=top_k, project_path=project_path, revision=revision)
    return results
