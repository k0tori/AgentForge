"""Anti-blind-spot tests for the persistence schema (design doc 12.1).

These exist because the failure mode they guard against is *silent*.  A
``SQLModel`` table class that nothing imports is still a perfectly valid class;
``SQLModel.metadata`` is simply empty, and ``SQLModel.metadata.create_all``
succeeds while creating nothing at all.  That is exactly how 缺陷 9
("PostgreSQL 空壳") happened: the deployment reported a healthy start-up and
had zero tables.

So the assertions here are about *registration* and *DDL*, not about source
text — reading the file would not have caught the bug either.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.schema import CreateTable
from sqlmodel import SQLModel

from src.storage.models import PERSISTED_TABLES

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Column names each table must expose, straight from design doc 12.1.
EXPECTED_COLUMNS: dict[str, set[str]] = {
    "tasks": {
        "id",
        "user_intent",
        "status",
        "codebase_path",
        "options",
        "created_at",
        "completed_at",
    },
    "sprints": {
        "id",
        "task_id",
        "sprint_number",
        "goal",
        "status",
        "retry_count",
        "created_at",
    },
    "contracts": {
        "id",
        "sprint_id",
        "description",
        "acceptance_criteria",
        "status",
        "evidence",
        "created_at",
    },
    "evaluations": {
        "id",
        "task_id",
        "sprint_id",
        "overall_score",
        "dimensions",
        "verdict",
        "blocking_issues",
        "non_blocking_issues",
        "created_at",
    },
    "traces": {
        "id",
        "task_id",
        "trace_data",
        "total_tokens",
        "total_duration_ms",
        "estimated_cost_cny",
        "created_at",
    },
    "agent_eval_scores": {
        "id",
        "task_id",
        "sprint_id",
        "faithfulness",
        "answer_relevancy",
        "context_precision",
        "context_recall",
        "tool_call_accuracy",
        "task_completion_rate",
        "step_reasonableness",
        "intent_satisfaction",
        "created_at",
    },
}

#: JSON-typed columns, which must be JSONB on PostgreSQL.
JSONB_COLUMNS: dict[str, list[str]] = {
    "tasks": ["options"],
    "contracts": ["acceptance_criteria", "evidence"],
    "evaluations": ["dimensions", "blocking_issues", "non_blocking_issues"],
    "traces": ["trace_data"],
}


def _pg_ddl(table_name: str) -> str:
    table = SQLModel.metadata.tables[table_name]
    return str(CreateTable(table).compile(dialect=postgresql.dialect()))


def _column_ddl(table_name: str, column: str) -> str:
    """The DDL line declaring ``column`` in ``table_name``."""
    for line in _pg_ddl(table_name).splitlines():
        stripped = line.strip().rstrip(",")
        if stripped.startswith(column + " "):
            return stripped
    raise AssertionError(f"{column} not found in {table_name} DDL")


# ---------------------------------------------------------------------------
# Registration — the actual 缺陷 9 root cause
# ---------------------------------------------------------------------------


def test_all_six_tables_are_registered():
    """Every table from 12.1 must be present in SQLModel.metadata."""
    missing = set(PERSISTED_TABLES) - set(SQLModel.metadata.tables)
    assert not missing, f"tables never registered: {sorted(missing)}"


def test_importing_database_module_registers_every_table():
    """Importing ``src.storage.database`` alone must populate the metadata.

    Run in a subprocess so a module already imported by the test session cannot
    mask a missing import.  This is the regression test for 缺陷 9: without the
    explicit ``from src.storage import models`` in ``database.py``, ``init_db()``
    reports success and creates nothing.
    """
    code = (
        "import src.storage.database;"  # noqa: E702
        "from sqlmodel import SQLModel;"
        "print(','.join(sorted(SQLModel.metadata.tables)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
    )
    assert result.returncode == 0, result.stderr

    registered = set(result.stdout.strip().split(","))
    assert registered == set(PERSISTED_TABLES), (
        "importing src.storage.database must register exactly the six 12.1 tables; "
        f"got {sorted(registered)}"
    )


def test_vector_tables_are_not_in_sqlmodel_metadata():
    """The pgvector tables stay out of SQLModel.metadata — they are raw DDL.

    Pinned because "six tables" is only true while these two live elsewhere; if
    someone moves them in, ``init_db()`` would start trying to create them
    without the ``vector`` extension.
    """
    assert "code_embeddings" not in SQLModel.metadata.tables
    assert "best_practice_embeddings" not in SQLModel.metadata.tables


# ---------------------------------------------------------------------------
# Shape — columns and keys
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("table_name", sorted(EXPECTED_COLUMNS))
def test_table_has_exactly_the_expected_columns(table_name: str):
    actual = set(SQLModel.metadata.tables[table_name].c.keys())
    assert actual == EXPECTED_COLUMNS[table_name]


@pytest.mark.parametrize("table_name", sorted(EXPECTED_COLUMNS))
def test_primary_key_is_a_single_uuid(table_name: str):
    table = SQLModel.metadata.tables[table_name]
    assert [c.name for c in table.primary_key.columns] == ["id"]
    assert _column_ddl(table_name, "id").startswith("id UUID")


@pytest.mark.parametrize(
    ("table_name", "fk_column", "target"),
    [
        ("sprints", "task_id", "tasks.id"),
        ("contracts", "sprint_id", "sprints.id"),
        ("evaluations", "task_id", "tasks.id"),
        ("evaluations", "sprint_id", "sprints.id"),
        ("traces", "task_id", "tasks.id"),
        ("agent_eval_scores", "task_id", "tasks.id"),
        ("agent_eval_scores", "sprint_id", "sprints.id"),
    ],
)
def test_foreign_keys_point_at_the_right_table(table_name: str, fk_column: str, target: str):
    column = SQLModel.metadata.tables[table_name].c[fk_column]
    targets = {fk.target_fullname for fk in column.foreign_keys}
    assert targets == {target}


# ---------------------------------------------------------------------------
# Types that are easy to get silently wrong
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("table_name", sorted(JSONB_COLUMNS))
def test_json_columns_are_jsonb_on_postgres(table_name: str):
    """A bare ``dict`` field would emit JSON, losing JSONB's operators.

    Checked at the type level *and* in the rendered DDL, because the type is
    what a future refactor would change and the DDL is what actually ships.
    """
    table = SQLModel.metadata.tables[table_name]
    for column_name in JSONB_COLUMNS[table_name]:
        impl = table.c[column_name].type.dialect_impl(postgresql.dialect())
        assert isinstance(impl, postgresql.JSONB), (
            f"{table_name}.{column_name} is {type(impl).__name__}, not JSONB"
        )
        assert "JSONB" in _column_ddl(table_name, column_name)


@pytest.mark.parametrize("table_name", sorted(EXPECTED_COLUMNS))
def test_timestamps_are_timezone_aware_on_postgres(table_name: str):
    ddl = _pg_ddl(table_name)
    assert "TIMESTAMP WITH TIME ZONE" in ddl
    # A naive TIMESTAMP would silently drop the offset on write.
    assert "TIMESTAMP WITHOUT TIME ZONE" not in ddl


def test_same_models_are_creatable_on_sqlite():
    """The repository tests run on SQLite, so the schema must compile there too.

    JSONB and native UUID are PostgreSQL-only; the variant types degrade to
    JSON / CHAR(32) instead of raising.
    """
    for table_name in PERSISTED_TABLES:
        ddl = str(CreateTable(SQLModel.metadata.tables[table_name]).compile(dialect=sqlite.dialect()))
        assert "CREATE TABLE" in ddl

    assert isinstance(
        SQLModel.metadata.tables["traces"].c.trace_data.type.dialect_impl(sqlite.dialect()),
        sqlite.JSON,
    )


# ---------------------------------------------------------------------------
# Default-FAIL, at the storage layer
# ---------------------------------------------------------------------------


def test_contract_status_defaults_to_fail_in_python():
    """Default-FAIL is a harness invariant (hard constraint 2), so the ORM
    default must not be something optimistic like "PENDING"."""
    import uuid

    from src.storage.models import Contract

    assert Contract(sprint_id=uuid.uuid4(), description="x").status == "FAIL"


def test_contract_status_defaults_to_fail_in_sql():
    """The database itself must refuse to invent a non-FAIL default.

    The Python default only covers ORM writes; a hand-written INSERT would
    otherwise be able to create a row with no status at all.
    """
    line = _column_ddl("contracts", "status")
    assert "NOT NULL" in line
    assert "DEFAULT 'FAIL'" in line


def test_task_and_sprint_status_have_server_defaults():
    assert "DEFAULT 'pending'" in _column_ddl("tasks", "status")
    assert "DEFAULT 'pending'" in _column_ddl("sprints", "status")
    assert "DEFAULT 0" in _column_ddl("sprints", "retry_count")


def test_trace_data_is_not_nullable():
    """A trace row with no trace is worse than no row: it looks like evidence."""
    assert "NOT NULL" in _column_ddl("traces", "trace_data")
    assert "NOT NULL" in _column_ddl("contracts", "acceptance_criteria")
    assert "NOT NULL" in _column_ddl("evaluations", "dimensions")
