"""Tests for the deterministic RAGAS-style metrics and their wiring.

`ragas.py` was a stub raising NotImplementedError. It now implements the
four metrics as content-token overlap measures (documented there as
RAGAS-*style* approximations, not the ragas library's LLM metrics), the
Generator stashes retrieved contents in harness-owned state, and the
persistence side channel computes the metrics after each evaluation and
appends an `agent_eval_scores` row. The Evaluator never sees the
contexts: fresh-context isolation is preserved, and the persistence
tests here prove the metrics land in the database exactly when contexts
exist — and that no all-NULL row is written when they do not.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlmodel import SQLModel

from src.agents.generator import GeneratorAgent
from src.harness.evaluation.ragas import RAGASEvaluator, contexts_from_hits
from src.storage import repositories as repo
from src.storage.persistence import PersistenceRecorder
from src.tools.registry import registry
from src.workflow.state import AgentState

# ---------------------------------------------------------------------------
# Metric definitions
# ---------------------------------------------------------------------------


def test_faithfulness_is_answer_token_coverage():
    ev = RAGASEvaluator()
    assert ev.faithfulness("tag model link", "tag model") == pytest.approx(2 / 3)
    assert ev.faithfulness("tag model", "tag model link") == 1.0
    assert ev.faithfulness("tag model", "unrelated words") == 0.0


def test_answer_relevancy_is_question_answer_f1():
    ev = RAGASEvaluator()
    # Q={tag,model} A={tag,model,link}: P=2/3, R=1 -> F1=0.8
    assert ev.answer_relevancy("Tag model", "tag model link") == pytest.approx(0.8)
    assert ev.answer_relevancy("Tag model", "tag model") == 1.0
    assert ev.answer_relevancy("Tag model", "something else entirely") == 0.0


def test_context_precision_is_mean_question_coverage():
    ev = RAGASEvaluator()
    contexts = ["tag model", "unrelated stuff"]
    assert ev.context_precision("Tag model", contexts) == pytest.approx(0.5)
    assert ev.context_precision("Tag model", []) == 0.0


def test_context_recall_is_union_coverage():
    ev = RAGASEvaluator()
    contexts = ["tag only", "model here"]
    assert ev.context_recall("tag model link", contexts) == pytest.approx(2 / 3)


def test_stopwords_do_not_inflate_overlap():
    ev = RAGASEvaluator()
    # Only function words overlap; content tokens share nothing.
    assert ev.faithfulness("the cache is a thing", "the a is of") == 0.0


def test_empty_inputs_have_documented_semantics():
    ev = RAGASEvaluator()
    assert ev.faithfulness("", "anything") == 1.0  # vacuously faithful
    assert ev.faithfulness("tag", "") == 0.0
    assert ev.answer_relevancy("", "anything") == 1.0
    assert ev.answer_relevancy("question", "") == 0.0
    assert ev.context_recall("", []) == 1.0
    assert ev.context_recall("tag", []) == 0.0


def test_evaluate_all_keys_match_persistence_columns():
    ev = RAGASEvaluator()
    metrics = ev.evaluate_all("Tag model", "tag model link", ["tag model", "unrelated stuff"])
    assert set(metrics) == {
        "faithfulness",
        "answer_relevancy",
        "context_precision",
        "context_recall",
    }
    assert metrics["faithfulness"] == pytest.approx(2 / 3)
    assert metrics["answer_relevancy"] == pytest.approx(0.8)
    assert metrics["context_precision"] == pytest.approx(0.5)
    assert metrics["context_recall"] == pytest.approx(2 / 3)
    # Every value is a real score in [0, 1], never a stub 0.0-by-default.
    assert all(0.0 <= v <= 1.0 for v in metrics.values())


async def test_async_interface_and_hits_extraction():
    ev = RAGASEvaluator()
    assert await ev.evaluate_faithfulness("tag model", "tag model") == 1.0
    hits = [
        {"content": "tag model code", "similarity": 0.9},
        {"content": "more tag", "similarity": 0.5},
        {"no_content": True},
        "plain string context",
        42,
    ]
    assert contexts_from_hits(hits) == ["tag model code", "more tag", "plain string context"]
    assert contexts_from_hits(None) == []
    assert contexts_from_hits("not a list") == []
    metrics = await ev.evaluate_from_hits("Tag model", "tag model code", hits)
    assert metrics["faithfulness"] == 1.0


# ---------------------------------------------------------------------------
# Generator stash
# ---------------------------------------------------------------------------


class _SequenceLLM:
    def __init__(self, script: list[dict | None]) -> None:
        self._script = list(script)
        self.total_tokens_used = 0
        self.responses_served = 0

    def build_messages(self, system: str, user: str) -> list:
        return [SystemMessage(content=system), HumanMessage(content=user)]

    async def chat(self, messages, tools=None, tool_choice=None):  # noqa: ANN001, ARG002
        self.responses_served += 1
        self.total_tokens_used += 100
        item = self._script.pop(0) if self._script else None
        msg = AIMessage(content="" if item else "done")
        if item is not None:
            msg.tool_calls = [{
                "id": f"call_{self.responses_served}",
                "name": item["tool"],
                "args": dict(item["args"]),
            }]
        return msg


def _codebase(root: Path) -> Path:
    (root / "src").mkdir(parents=True)
    (root / "src" / "note.py").write_text("class Note:\n    pass\n", encoding="utf-8")
    (root / "CONVENTIONS.md").write_text("# Conventions\n", encoding="utf-8")
    return root


def _state(codebase: Path) -> AgentState:
    return {
        "request": "Add Tag",
        "plan": [],
        "sprint_contract": [{"id": "c1", "description": "x", "status": "FAIL", "evidence": ""}],
        "execution_trace": [],
        "code_diff": "",
        "eval_feedback": None,
        "retrieval_contexts": ["pre-existing context"],
        "retry_count": 0,
        "task_id": "ragas-stash-test",
        "codebase_path": str(codebase),
        "sprint_workspace": "",
        "current_sprint": 1,
        "final_verdict": None,
        "error": None,
    }


async def test_generator_stashes_retrieved_contexts_deduped(tmp_path: Path, monkeypatch):
    codebase = _codebase(tmp_path / "toy")
    original = registry.execute

    async def fake_execute(name, **kwargs):
        if name == "retrieval_search":
            return [
                {"content": "tag model code"},
                {"content": "tag model code"},  # duplicate must collapse
                {"content": "other pattern"},
            ]
        return await original(name, **kwargs)

    monkeypatch.setattr(registry, "execute", fake_execute)
    llm = _SequenceLLM([
        {"tool": "retrieval_search", "args": {"query": "tag model", "top_k": 3}},
        None,
    ])
    agent = GeneratorAgent(llm)

    result = await agent.execute(_state(codebase))

    assert result["retrieval_contexts"] == [
        "pre-existing context",
        "tag model code",
        "other pattern",
    ]


# ---------------------------------------------------------------------------
# Persistence wiring (real sqlite, mirrors test_persistence_recorder.py)
# ---------------------------------------------------------------------------


@pytest.fixture
async def factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def recorder(factory) -> PersistenceRecorder:
    return PersistenceRecorder(enabled=True, session_factory=factory)


def _eval_state(task_id: uuid.UUID, **overrides) -> dict:
    state = {
        "task_id": str(task_id),
        "plan": [{"id": 1, "description": "Tag model", "criteria": []}],
        "current_sprint": 1,
        "sprint_contract": [],
        "retry_count": 0,
        "final_verdict": None,
        "execution_trace": [],
        "code_diff": "tag model link",
        "retrieval_contexts": ["tag model", "unrelated stuff"],
        "cost_breakdown": {},
        "dimension_scores": {},
        "blocking_issues": [],
    }
    state.update(overrides)
    return state


async def test_evaluation_recorded_writes_ragas_row(recorder, factory):
    task_id = uuid.uuid4()
    assert await recorder.task_started(task_id=task_id, intent="Add Tag") is True
    assert await recorder.evaluation_recorded(_eval_state(task_id)) is True

    async with factory() as session:
        rows = await repo.list_agent_eval_scores(session, task_id)
    assert len(rows) == 1
    row = rows[0]
    assert row.faithfulness == pytest.approx(2 / 3)
    assert row.answer_relevancy == pytest.approx(0.8)
    assert row.context_precision == pytest.approx(0.5)
    assert row.context_recall == pytest.approx(2 / 3)
    # Custom metrics are not computed here and must stay NULL, not zero.
    assert row.tool_call_accuracy is None


async def test_evaluation_recorded_without_contexts_writes_no_row(recorder, factory):
    task_id = uuid.uuid4()
    assert await recorder.task_started(task_id=task_id, intent="Add Tag") is True
    state = _eval_state(task_id, retrieval_contexts=[])
    assert await recorder.evaluation_recorded(state) is True

    async with factory() as session:
        rows = await repo.list_agent_eval_scores(session, task_id)
    assert rows == []
