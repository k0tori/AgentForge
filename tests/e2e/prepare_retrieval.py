"""Validate a disposable smoke project's local retrieval stack before spending tokens."""
from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from src.config import has_model_credential, settings
from src.harness.ablation.fixture import copy_fixture
from src.retrieval.indexer import index_all
from src.retrieval.search import search
from src.storage.cache import close_redis
from src.storage.database import engine, init_db
from src.storage.vector import init_vector_tables


async def main() -> None:
    if has_model_credential() or settings.SANDBOX_MODE != "docker":
        raise RuntimeError("Run the preflight in the isolated, keyless smoke project")
    try:
        await init_db()
        await init_vector_tables()
        with tempfile.TemporaryDirectory() as directory:
            repo = copy_fixture(Path(settings.TOY_REPO_PATH), Path(directory) / "source", pre_tag=True)
            counts = await index_all(str(repo))
            hits = await search("create and update notes", project_path=str(repo))
            if not counts["code_chunks"] or not counts["conventions"] or not hits:
                raise RuntimeError("MiniLM indexing and search must both work before a paid smoke")
            print("REAL_RETRIEVAL_READY", counts, "hits", len(hits))
    finally:
        await close_redis()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
