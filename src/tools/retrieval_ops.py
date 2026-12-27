from __future__ import annotations

import asyncio
import logging
import os

from src.config import settings
from src.retrieval.context import project_path_var, retrieval_enabled
from src.retrieval.search import search
from src.tools.registry import registry


async def retrieval_search(query: str, top_k: int = 5) -> list[dict]:
    """RAG-as-Tool: search code and conventions for relevant context.

    Searches indexed code chunks and best practices using vector similarity.
    All hits are limited to the task codebase when one is active.
    """
    if not retrieval_enabled.get():
        return []
    project_path = project_path_var.get() or os.path.abspath(settings.TOY_REPO_PATH)
    try:
        async with asyncio.timeout(settings.RETRIEVAL_TIMEOUT_SECONDS):
            return await search(query, top_k=top_k, project_path=project_path)
    except Exception as exc:
        # Driver exceptions can contain bind values or connection details.
        logging.getLogger(__name__).warning("Retrieval unavailable (%s)", type(exc).__name__)
        return []


registry.register(
    name="retrieval_search",
    func=retrieval_search,
    description="Search code repository and conventions for relevant context using RAG.",
)
