from __future__ import annotations

import json

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.config import settings
from src.storage.database import async_session_factory

# Allowlist of tables that accept embeddings — prevents SQL injection via table name
ALLOWED_EMBEDDING_TABLES = frozenset({"code_embeddings", "best_practice_embeddings"})

# Columns that actually exist. Search and insert must stay inside these sets.
CODE_TABLE_COLUMNS = frozenset({
    "id", "project_path", "file_path", "chunk_type", "chunk_name",
    "content", "embedding", "metadata", "created_at", "updated_at",
})
PRACTICE_TABLE_COLUMNS = frozenset({
    "id", "project_path", "category", "title", "content", "embedding", "source", "created_at",
})
CODE_INSERT_FIELDS = frozenset({"project_path", "file_path", "chunk_type", "chunk_name"})
PRACTICE_INSERT_FIELDS = frozenset({"project_path", "category", "title", "source"})


def embedding_type_ddl() -> str:
    """pgvector column type from the configured dimension."""
    dim = int(settings.EMBEDDING_DIM)
    if not 1 <= dim <= 4096:
        raise ValueError(f"EMBEDDING_DIM out of range: {dim}")
    return f"VECTOR({dim})"


def insert_statement(table: str, extra: dict) -> tuple[str, list[str]]:
    """Build a parameterized INSERT. Extra keys must be real columns of `table`.

    best_practice_embeddings has no metadata column; code_embeddings does.
    """
    _validate_table_name(table)
    allowed = CODE_INSERT_FIELDS if table == "code_embeddings" else PRACTICE_INSERT_FIELDS
    unknown = set(extra) - allowed
    if unknown:
        raise ValueError(f"Unexpected columns for {table}: {sorted(unknown)}")

    if table == "code_embeddings":
        columns = ["content", "embedding", "metadata"]
        values = [":content", "CAST(:embedding AS vector)", "CAST(:metadata AS jsonb)"]
    else:
        columns = ["content", "embedding"]
        values = [":content", "CAST(:embedding AS vector)"]

    for key in extra:
        columns.append(key)
        values.append(f":{key}")

    sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(values)})"
    return sql, columns


def build_search_sql(table: str) -> str:
    """Rank exactly within one repository, including small or newly created indexes."""
    _validate_table_name(table)
    if table == "code_embeddings":
        columns = """
            metadata, file_path, chunk_type, chunk_name, project_path,
            NULL::varchar AS category, NULL::text AS title, NULL::text AS source
        """
    else:
        columns = """
            NULL::jsonb AS metadata, NULL::text AS file_path,
            NULL::varchar AS chunk_type, NULL::text AS chunk_name, project_path,
            category, title, source
        """
    return f"""
        SELECT id, content, {columns}, 1 - (embedding <=> CAST(:query AS vector)) AS similarity
        FROM {table}
        WHERE project_path = :project_path AND embedding IS NOT NULL
        ORDER BY similarity DESC NULLS LAST, id
        LIMIT :limit
    """


async def init_vector_tables() -> None:
    """Create pgvector tables and indexes."""
    vector_type = embedding_type_ddl()
    async with async_session_factory() as session:
        await session.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
        await session.execute(text("""
            CREATE TABLE IF NOT EXISTS retrieval_projects (
                project_path TEXT PRIMARY KEY,
                embedding_profile TEXT NOT NULL,
                content_hash TEXT,
                revision UUID NOT NULL DEFAULT gen_random_uuid()
            )
        """))
        await session.execute(text(f"""
            CREATE TABLE IF NOT EXISTS code_embeddings (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                project_path TEXT NOT NULL,
                file_path TEXT NOT NULL,
                chunk_type VARCHAR(20) NOT NULL,
                chunk_name TEXT NOT NULL,
                content TEXT NOT NULL,
                embedding {vector_type},
                metadata JSONB,
                created_at TIMESTAMPTZ DEFAULT NOW(),
                updated_at TIMESTAMPTZ DEFAULT NOW()
            )
        """))
        await session.execute(text(f"""
            CREATE TABLE IF NOT EXISTS best_practice_embeddings (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                project_path TEXT NOT NULL,
                category VARCHAR(50) NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                embedding {vector_type},
                source TEXT,
                created_at TIMESTAMPTZ DEFAULT NOW()
            )
        """))
        # Legacy conventions have no verifiable owner. Leave those rows unassigned
        # and invisible until each repository is indexed from its own files.
        await session.execute(text(
            "ALTER TABLE best_practice_embeddings ADD COLUMN IF NOT EXISTS project_path TEXT"
        ))
        for table in ALLOWED_EMBEDDING_TABLES:
            await session.execute(text(f"CREATE INDEX IF NOT EXISTS idx_{table}_project ON {table} (project_path)"))
        await session.commit()


def _embedding_profile() -> str:
    return json.dumps([settings.EMBEDDING_MODEL, settings.EMBEDDING_DIM, settings.EMBEDDING_USE_SYMBOLS])


async def snapshot_matches(
    session: AsyncSession, project_path: str, content_hash: str, code_count: int, practice_count: int,
) -> bool:
    """Reuse only an intact full index built with these embedding settings."""
    return bool(await session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM retrieval_projects
            WHERE project_path = :path AND embedding_profile = :profile AND content_hash = :digest
              AND (SELECT count(*) FROM code_embeddings WHERE project_path = :path) = :code_count
              AND (SELECT count(*) FROM best_practice_embeddings WHERE project_path = :path) = :practice_count
        )
    """), {
        "path": project_path, "profile": _embedding_profile(), "digest": content_hash,
        "code_count": code_count, "practice_count": practice_count,
    }))


async def rotate_revision(session: AsyncSession, project_path: str, content_hash: str | None) -> None:
    """Serialize writers on the project row and publish a new cache namespace on commit."""
    revision = await session.scalar(text("""
        INSERT INTO retrieval_projects (project_path, embedding_profile, content_hash)
        VALUES (:path, :profile, :digest)
        ON CONFLICT (project_path) DO UPDATE
        SET revision = gen_random_uuid(), embedding_profile = EXCLUDED.embedding_profile,
            content_hash = EXCLUDED.content_hash
        WHERE EXCLUDED.content_hash IS NOT NULL OR retrieval_projects.embedding_profile = EXCLUDED.embedding_profile
        RETURNING revision
    """), {"path": project_path, "profile": _embedding_profile(), "digest": content_hash})
    if revision is None:
        raise ValueError("Embedding settings changed. Rebuild code and conventions together with index_all().")


async def project_revision(session: AsyncSession, project_path: str) -> str | None:
    revision = await session.scalar(
        text("SELECT revision FROM retrieval_projects WHERE project_path = :path AND embedding_profile = :profile"),
        {"path": project_path, "profile": _embedding_profile()},
    )
    return str(revision) if revision is not None else None


async def check_vector_storage(session: AsyncSession) -> None:
    """Validate both search statements, including the vector type, without reading project data."""
    dimensions = await session.scalars(text("""
        SELECT format_type(atttypid, atttypmod)
        FROM pg_attribute
        WHERE attrelid IN ('code_embeddings'::regclass, 'best_practice_embeddings'::regclass)
          AND attname = 'embedding' AND NOT attisdropped
    """))
    if dimensions.all() != [embedding_type_ddl().lower()] * 2:
        raise ValueError("Storage does not match the configured embedding dimension")
    await project_revision(session, "")
    probe = [1.0] + [0.0] * (settings.EMBEDDING_DIM - 1)
    for table in ALLOWED_EMBEDDING_TABLES:
        await search_similar(session, table, probe, project_path="", top_k=0)


def _validate_table_name(table: str) -> None:
    """Validate table name against allowlist to prevent SQL injection."""
    if table not in ALLOWED_EMBEDDING_TABLES:
        raise ValueError(
            f"Invalid table name: '{table}'. "
            f"Allowed tables: {ALLOWED_EMBEDDING_TABLES}"
        )


async def insert_embedding(
    session: AsyncSession,
    table: str,
    content: str,
    embedding: list[float],
    metadata: dict | None = None,
    **kwargs,
) -> None:
    """Insert an embedding into the specified table.

    Extra columns (project_path, file_path, chunk_type, chunk_name for code_embeddings;
    project_path, category, title, source for best_practice_embeddings) can be passed via kwargs.
    """
    expected_dim = int(settings.EMBEDDING_DIM)
    if len(embedding) != expected_dim:
        raise ValueError(f"Embedding dim {len(embedding)} does not match EMBEDDING_DIM {expected_dim}")
    embedding_str = "[" + ",".join(str(x) for x in embedding) + "]"
    sql, columns = insert_statement(table, kwargs)
    params: dict = {"content": content, "embedding": embedding_str}
    if "metadata" in columns:
        params["metadata"] = "{}" if metadata is None else json.dumps(metadata)
    params.update(kwargs)
    await session.execute(text(sql), params)


async def delete_by_project_path(
    session: AsyncSession,
    project_path: str,
) -> int:
    """Delete all code_embeddings for a given project path. Returns deleted count."""
    result = await session.execute(
        text("DELETE FROM code_embeddings WHERE project_path = :path"),
        {"path": project_path},
    )
    return result.rowcount


async def delete_best_practice_embeddings(
    session: AsyncSession,
    project_path: str,
) -> int:
    """Remove only this repository's conventions."""
    result = await session.execute(
        text("DELETE FROM best_practice_embeddings WHERE project_path = :path"),
        {"path": project_path},
    )
    return result.rowcount


async def delete_project_index(session: AsyncSession, project_path: str) -> None:
    """Retire the cache revision and both collections in the caller's transaction."""
    await session.execute(text("DELETE FROM retrieval_projects WHERE project_path = :path"), {"path": project_path})
    await delete_by_project_path(session, project_path)
    await delete_best_practice_embeddings(session, project_path)


async def search_similar(
    session: AsyncSession,
    table: str,
    query_embedding: list[float],
    *,
    project_path: str,
    top_k: int = 5,
) -> list[dict]:
    """Search for similar embeddings using cosine distance."""
    embedding_str = "[" + ",".join(str(x) for x in query_embedding) + "]"
    result = await session.execute(
        text(build_search_sql(table)),
        {"query": embedding_str, "limit": top_k, "project_path": project_path},
    )
    rows = result.fetchall()
    return [
        {
            "id": str(row[0]),
            "content": row[1],
            "metadata": row[2],
            "file_path": row[3],
            "chunk_type": row[4],
            "chunk_name": row[5],
            "project_path": row[6],
            "category": row[7],
            "title": row[8],
            "source": row[9],
            "similarity": row[10],
        }
        for row in rows
    ]
