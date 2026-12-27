from __future__ import annotations

import asyncio
import hmac
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from src.api.routes.codebases import router as codebases_router
from src.api.routes.health import router as health_router
from src.api.routes.tasks import router as tasks_router
from src.api.routes.tasks import shutdown_workers
from src.api.task_manager import WorkerBusyError, task_manager
from src.config import settings
from src.logging_config import setup_logging
from src.retrieval.indexer import sweep_upload_indexes
from src.storage.cache import close_redis
from src.storage.database import engine, init_db
from src.storage.persistence import default_recorder as persistence
from src.storage.vector import init_vector_tables

# Setup logging on import
setup_logging()

logger = logging.getLogger(__name__)


class APIKeyMiddleware(BaseHTTPMiddleware):
    """Require X-API-Key on every route except the health check.

    A missing or blank API_KEY is not a bypass. Those requests are rejected.
    """

    async def dispatch(self, request: Request, call_next):
        if request.url.path == "/api/v1/health":
            return await call_next(request)

        expected = settings.API_KEY.strip()
        provided = request.headers.get("X-API-Key")
        if not expected or provided is None or not hmac.compare_digest(provided.encode(), expected.encode()):
            return JSONResponse(
                status_code=401,
                content={"detail": "Invalid or missing API key"},
            )

        return await call_next(request)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application lifespan: initialize storage on startup, close on shutdown."""
    logger.info("Starting AgentForge application")
    try:
        interrupted = task_manager.bind(settings.TASK_DB_PATH)
    except WorkerBusyError:
        logger.error(
            "Refusing to start a second task worker for %s. "
            "In-flight tasks were left with the live owner.",
            settings.TASK_DB_PATH,
        )
        raise
    if interrupted:
        logger.info("Marked %s in-flight tasks interrupted", interrupted)
    try:
        swept = task_manager.cleanup_expired_bundles()
        if swept["expired"] or swept["orphans"]:
            logger.info("Startup bundle sweep removed expired=%s orphans=%s", swept["expired"], swept["orphans"])
    except Exception:
        logger.warning("Startup bundle sweep failed; tasks continue without it", exc_info=True)
    async def _index_background() -> None:
        try:
            from src.retrieval.indexer import index_all
            result = await index_all()
            app.state.retrieval_ready = any(result.values())
            logger.info("RAG indexing complete: %s", result)
        except Exception:
            logger.warning("RAG indexing failed; retrieval is degraded for this process")

    app.state.index_task = None
    app.state.retrieval_ready = False
    try:
        try:
            await init_db()
        except Exception:
            logger.warning("Postgres init failed. Task API remains available without vector storage")
        else:
            try:
                await init_vector_tables()
                await sweep_upload_indexes(task_manager.has_codebase)
                app.state.index_task = asyncio.create_task(_index_background())
            except Exception:
                logger.warning("Vector storage unavailable. Task API remains available")
            try:
                expired_ids = task_manager.expired_terminal_task_ids()
                if expired_ids:
                    removed = await persistence.cleanup_expired_records(expired_ids)
                    if removed:
                        logger.info("Startup side-channel sweep removed records for %d expired tasks", removed)
            except Exception:
                logger.warning("Startup side-channel sweep failed; tasks continue without it", exc_info=True)
        logger.info("AgentForge application started")
        yield
    finally:
        logger.info("Shutting down AgentForge application")
        try:
            if app.state.index_task is not None:
                app.state.index_task.cancel()
                await asyncio.gather(app.state.index_task, return_exceptions=True)
            await shutdown_workers()
        finally:
            task_manager.use_memory()
            try:
                await close_redis()
            finally:
                await engine.dispose()


app = FastAPI(
    title="AgentForge",
    description="Planner-Generator-Evaluator code assistant",
    version="0.1.0",
    lifespan=lifespan,
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add API key middleware
app.add_middleware(APIKeyMiddleware)

app.include_router(health_router)
app.include_router(codebases_router, prefix="/api/v1")
app.include_router(tasks_router, prefix="/api/v1")
