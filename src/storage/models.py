"""SQLModel tables for the persistence layer (design doc 12.1).

Six tables, matching section 12.1 of the design document one-for-one:

    tasks / sprints / contracts / evaluations / traces / agent_eval_scores

The pgvector tables (``code_embeddings`` / ``best_practice_embeddings``) are
deliberately **not** here — they live in ``src/storage/vector.py`` and are
created with raw DDL, because they need the ``vector`` extension and an ivfflat
index.  Keeping them out means ``SQLModel.metadata`` is exactly these six.

Importing this module is what populates ``SQLModel.metadata``.  ``init_db()``
in ``database.py`` calls ``SQLModel.metadata.create_all``, so if nothing imports
this module the call silently creates **zero** tables — that was 缺陷 9
("PostgreSQL 空壳").  ``database.py`` therefore imports this module explicitly,
and ``tests/unit/test_storage_models.py`` pins that down.

Note on the ORM trap documented in ``toy-repo/CONVENTIONS.md`` §8: this module
uses ``from __future__ import annotations`` freely because it declares **no**
``Relationship``.  A model module that *does* declare relationships must drop
the future import — see that section.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql
from sqlmodel import Field, SQLModel

# JSONB on PostgreSQL (design doc 12.1), plain JSON everywhere else.
#
# A bare `dict` annotation would make SQLModel emit `JSON` on Postgres, silently
# losing JSONB's indexing and containment operators.  Declaring the type
# explicitly fixes that, and the `.with_variant` keeps the same models creatable
# on SQLite so the repository layer can be unit-tested without a live database.
# `test_storage_models.py` compiles the DDL for the Postgres dialect and asserts
# it says JSONB — the intent is checked, not the source text.
JSONType = sa.JSON().with_variant(postgresql.JSONB, "postgresql")


def utcnow() -> datetime:
    """Timezone-aware "now" — every timestamp column in 12.1 is TIMESTAMPTZ."""
    return datetime.now(UTC)


# Reused so the timezone is impossible to forget on a new column.
TZDateTime = sa.DateTime(timezone=True)

# SQL-level literals for the server defaults below.  `sa.text` is used so the
# rendered DDL is unambiguous (`DEFAULT 'FAIL'`, not `DEFAULT FAIL`).
_FAIL_LITERAL = sa.text("'FAIL'")
_PENDING_LITERAL = sa.text("'pending'")
_ZERO_LITERAL = sa.text("0")


class Task(SQLModel, table=True):
    """``tasks`` — one row per PGE task."""

    __tablename__ = "tasks"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    user_intent: str
    status: str = Field(default="pending", max_length=20, sa_column_kwargs={"server_default": _PENDING_LITERAL})
    codebase_path: str | None = None
    options: dict | None = Field(default=None, sa_type=JSONType)
    created_at: datetime = Field(default_factory=utcnow, sa_type=TZDateTime)
    completed_at: datetime | None = Field(default=None, sa_type=TZDateTime)


class Sprint(SQLModel, table=True):
    """``sprints`` — one row per Sprint attempt of a task.

    ``retry_count`` is the retry counter *of that sprint*, matching the
    ``retry_count`` that resets whenever the Planner is re-run (缺陷 16).
    """

    __tablename__ = "sprints"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    sprint_number: int
    goal: str
    status: str = Field(default="pending", max_length=20, sa_column_kwargs={"server_default": _PENDING_LITERAL})
    retry_count: int = Field(default=0, sa_column_kwargs={"server_default": _ZERO_LITERAL})
    created_at: datetime = Field(default_factory=utcnow, sa_type=TZDateTime)


class Contract(SQLModel, table=True):
    """``contracts`` — one row per acceptance criterion.

    ``status`` defaults to ``"FAIL"`` on purpose.  This is the persistence-layer
    half of the Default-FAIL invariant (hard constraint 2): a row only becomes
    PASS when the Evaluator explicitly flips it.  Writing ``"PENDING"`` here
    would quietly reintroduce the optimistic default the whole harness is built
    to avoid, so ``test_storage_models.py`` asserts the default.
    """

    __tablename__ = "contracts"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    sprint_id: uuid.UUID = Field(foreign_key="sprints.id", index=True)
    description: str
    acceptance_criteria: dict = Field(default_factory=dict, sa_type=JSONType)
    # Both a Python default *and* a server default: the Python one covers ORM
    # writes, the SQL one means even a hand-written INSERT cannot create a
    # contract row that is not explicitly FAIL.  Default-FAIL has to hold at
    # every layer or it is not an invariant.
    status: str = Field(default="FAIL", max_length=20, sa_column_kwargs={"server_default": _FAIL_LITERAL})
    evidence: dict | None = Field(default=None, sa_type=JSONType)
    created_at: datetime = Field(default_factory=utcnow, sa_type=TZDateTime)


class Evaluation(SQLModel, table=True):
    """``evaluations`` — the Evaluator's report for one Sprint."""

    __tablename__ = "evaluations"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    # Nullable: a task-level verdict (no specific sprint) is representable.
    sprint_id: uuid.UUID | None = Field(default=None, foreign_key="sprints.id", index=True)
    verdict: str = Field(max_length=30)
    overall_score: float | None = None
    dimensions: dict = Field(default_factory=dict, sa_type=JSONType)
    blocking_issues: list | None = Field(default=None, sa_type=JSONType)
    non_blocking_issues: list | None = Field(default=None, sa_type=JSONType)
    created_at: datetime = Field(default_factory=utcnow, sa_type=TZDateTime)


class Trace(SQLModel, table=True):
    """``traces`` — the structured execution trace of a task, plus its cost.

    ``trace_data`` holds a ``TraceCollector.to_dict()`` document: a ``timeline``
    of steps (each naming its agent, action, sprint and tool calls) and a
    ``summary``.  Storing the trace in that shape is what makes replay possible
    at all — the Generator's raw per-tool-call log has no notion of which agent
    acted or in which sprint, which is exactly what replay compares.

    The column stays ``jsonb``, so the earlier list-shaped rows remain readable;
    :func:`src.harness.observability.replay.ReplayEngine` handles both.
    """

    __tablename__ = "traces"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    trace_data: dict = Field(default_factory=dict, sa_type=JSONType)
    total_tokens: int | None = None
    total_duration_ms: int | None = None
    estimated_cost_cny: float | None = None
    created_at: datetime = Field(default_factory=utcnow, sa_type=TZDateTime)


class AgentEvalScore(SQLModel, table=True):
    """``agent_eval_scores`` — RAGAS-style metrics plus custom agent metrics.

    The first four columns carry deterministic lexical approximations of
    the standard RAGAS metrics, computed by
    ``src.harness.evaluation.ragas.RAGASEvaluator`` (token-overlap based,
    reproducible — not the ragas library's LLM-judged scores). The last
    four are project-specific (named in RAGAS style, but not metrics the
    ragas library provides). Every column is nullable — the rows are
    written incrementally as metrics become available, and a missing
    metric must be distinguishable from a zero score.
    """

    __tablename__ = "agent_eval_scores"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    task_id: uuid.UUID = Field(foreign_key="tasks.id", index=True)
    sprint_id: uuid.UUID | None = Field(default=None, foreign_key="sprints.id", index=True)

    # Standard RAGAS metrics
    faithfulness: float | None = None
    answer_relevancy: float | None = None
    context_precision: float | None = None
    context_recall: float | None = None

    # Custom agent metrics
    tool_call_accuracy: float | None = None
    task_completion_rate: float | None = None
    step_reasonableness: float | None = None
    intent_satisfaction: float | None = None

    created_at: datetime = Field(default_factory=utcnow, sa_type=TZDateTime)


#: The six tables this module owns.  Kept as an explicit tuple so the
#: anti-blind-spot test can assert on it rather than re-listing names.
PERSISTED_TABLES: tuple[str, ...] = (
    "tasks",
    "sprints",
    "contracts",
    "evaluations",
    "traces",
    "agent_eval_scores",
)
