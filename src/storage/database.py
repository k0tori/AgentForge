from __future__ import annotations

from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

# Importing the models is what registers them in ``SQLModel.metadata``.
# ``init_db()`` below calls ``SQLModel.metadata.create_all``, which is a no-op
# on an empty registry — the call succeeds, logs nothing, and creates zero
# tables.  That silent failure was 缺陷 9 ("PostgreSQL 空壳"), so this import is
# load-bearing, not decorative; ``tests/unit/test_storage_models.py`` asserts it.
from src.config import settings
from src.storage import models  # noqa: F401

engine = create_async_engine(
    settings.DATABASE_URL,
    echo=False,
    connect_args={"timeout": 3},
)
async_session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency: yield an async DB session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """Create all tables defined by SQLModel metadata."""
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
