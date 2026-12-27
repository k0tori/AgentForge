"""Build code and conventions for one project, then publish them together."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import text

from src.config import settings
from src.harness.safety.hooks import pre_read_hook
from src.intake_lifecycle import is_intake_path
from src.retrieval.chunking import CodeChunk, chunk_directory, split_markdown_sections
from src.retrieval.embeddings import embedding_generator
from src.storage.database import async_session_factory
from src.storage.vector import (
    check_vector_storage,
    delete_best_practice_embeddings,
    delete_by_project_path,
    delete_project_index,
    insert_embedding,
    rotate_revision,
    snapshot_matches,
)

logger = logging.getLogger(__name__)


async def storage_available() -> bool:
    """Probe the configured vector schema without loading the embedding model."""
    try:
        async with asyncio.timeout(3), async_session_factory() as session:
            await check_vector_storage(session)
        return True
    except Exception:
        logger.warning("Vector storage is unavailable")
        return False


def _read_conventions(directory: str) -> list[tuple[str, str]]:
    path = Path(directory) / "CONVENTIONS.md"
    if path.is_symlink() or not path.is_file() or pre_read_hook(str(path), directory).exit_code:
        return []
    return split_markdown_sections(path.read_text(encoding="utf-8"))


async def _replace(
    project_path: str,
    *,
    chunks: list[CodeChunk] | None = None,
    sections: list[tuple[str, str]] | None = None,
    content_hash: str | None = None,
) -> None:
    """None leaves that collection alone. An empty list removes all its previous rows."""
    documents = [(c.file_path, c.chunk_name, c.content) for c in chunks or []]
    documents.extend(("CONVENTIONS.md", title, body) for title, body in sections or [])
    vectors = await asyncio.to_thread(embedding_generator.generate_index_embeddings, documents) if documents else []
    if len(vectors) != len(documents):
        raise ValueError("Embedding count does not match the number of source chunks")

    # Finish expensive work before acquiring a database connection or a row lock.
    async with async_session_factory.begin() as session:
        await rotate_revision(session, project_path, content_hash)
        if chunks == [] and sections == []:
            await delete_project_index(session, project_path)
            return
        if chunks is not None:
            await delete_by_project_path(session, project_path)
            for chunk, vector in zip(chunks, vectors[:len(chunks)], strict=True):
                await insert_embedding(
                    session, "code_embeddings", chunk.content, vector,
                    metadata=chunk.metadata, project_path=project_path, file_path=chunk.file_path,
                    chunk_type=chunk.chunk_type, chunk_name=chunk.chunk_name,
                )
        if sections is not None:
            await delete_best_practice_embeddings(session, project_path)
            for (title, body), vector in zip(sections, vectors[len(chunks or []):], strict=True):
                await insert_embedding(
                    session, "best_practice_embeddings", body, vector,
                    project_path=project_path, category="architecture", title=title, source="CONVENTIONS.md",
                )


def _directory(directory: str | None) -> str:
    path = os.path.abspath(directory or settings.TOY_REPO_PATH)
    if not os.path.isdir(path):
        raise NotADirectoryError(path)
    return path


async def index_directory(directory: str | None = None, project_path: str | None = None) -> int:
    """Refresh only the Python chunks of this project."""
    root = _directory(directory)
    chunks = await asyncio.to_thread(chunk_directory, root)
    await _replace(project_path or root, chunks=chunks)
    return len(chunks)


async def index_conventions(directory: str | None = None, project_path: str | None = None) -> int:
    """Refresh only this project's CONVENTIONS.md, including its removal."""
    root = _directory(directory)
    sections = await asyncio.to_thread(_read_conventions, root)
    await _replace(project_path or root, sections=sections)
    return len(sections)


def _snapshot(root: str) -> tuple[list[CodeChunk], list[tuple[str, str]], str]:
    """Hash precisely what is indexed, including source locations and section headings."""
    chunks = chunk_directory(root)
    sections = _read_conventions(root)
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(json.dumps(vars(chunk), sort_keys=True).encode())
    digest.update(json.dumps(sections).encode())
    return chunks, sections, digest.hexdigest()


async def index_all(directory: str | None = None) -> dict[str, int]:
    """Publish both collections and their cache revision in one transaction."""
    if not await storage_available():
        return {"code_chunks": 0, "conventions": 0}
    root = _directory(directory)
    chunks, sections, digest = await asyncio.to_thread(_snapshot, root)
    counts = {"code_chunks": len(chunks), "conventions": len(sections)}
    async with async_session_factory() as session:
        current = await snapshot_matches(session, root, digest, len(chunks), len(sections))
    if current:
        # A restart can leave a valid index but no usable query encoder.
        if await asyncio.to_thread(embedding_generator.get_dimension) != settings.EMBEDDING_DIM:
            raise ValueError("Embedding model dimension differs from storage")
        return counts
    await _replace(root, chunks=chunks, sections=sections, content_hash=digest)
    return counts


async def discard_upload_index(project_path: str) -> None:
    """Retire task-private source when its graph exits, including on cancellation."""
    if not is_intake_path(project_path):
        return
    try:
        async with asyncio.timeout(3), async_session_factory.begin() as session:
            await delete_project_index(session, project_path)
    except Exception:
        logger.warning("Upload index cleanup deferred until service startup")


async def sweep_upload_indexes(owns: Callable[[str], bool]) -> None:
    """At startup all previous tasks are terminal. Touch only this database's uploads."""
    try:
        async with asyncio.timeout(3), async_session_factory.begin() as session:
            projects = await session.scalars(text("SELECT project_path FROM retrieval_projects"))
            for path in projects:
                if is_intake_path(path) and owns(path):
                    await delete_project_index(session, path)
    except Exception:
        logger.warning("Startup upload index cleanup failed")
