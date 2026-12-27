"""Regression tests for the Generator's retry-recovery behaviour.

Background (docs/gap-closure-plan-2026-10-04.md, 缺陷 14):

On 2026-10-04 two real API runs of the Tag task both ended in `FAIL` + escalate.
The Generator's last attempt made 33 (resp. 21) tool calls and **zero** `write_file`
calls: it re-read the same files, got `BLOCKED: Action repeated too many times`,
and repeated the identical call until the budget ran out.  The root cause was that
`LoopController` state lives on the agent instance, which is created once in
`build_graph()` — so repeat counts accumulated across retries and eventually
blocked the reads the Generator needed to inspect the code it had to fix.

These tests pin down the fix: a stalled loop must stop early and say so, rather
than burning its whole budget producing nothing.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from src.agents.generator import GeneratorAgent
from src.config import settings
from src.harness.workspace import task_workspace_scope
from src.workflow.state import AgentState

CONVENTIONS = "# Conventions\n\n- Use snake_case\n"


def _make_codebase(root: Path) -> Path:
    """Create a minimal target codebase to seed the sprint workspace from."""
    (root / "src" / "models").mkdir(parents=True)
    (root / "src" / "models" / "note.py").write_text("class Note:\n    pass\n", encoding="utf-8")
    (root / "CONVENTIONS.md").write_text(CONVENTIONS, encoding="utf-8")
    return root


class _ScriptedLLM:
    """A fake LLM client that always emits the same scripted tool call."""

    def __init__(self, tool_name: str, args: dict) -> None:
        self._tool_name = tool_name
        self._args = args
        self.total_tokens_used = 0
        self.responses_served = 0

    def build_messages(self, system: str, user: str) -> list:
        return [SystemMessage(content=system), HumanMessage(content=user)]

    async def chat(self, messages, tools=None, tool_choice=None):  # noqa: ANN001, ARG002
        self.responses_served += 1
        self.total_tokens_used += 100
        msg = AIMessage(content="")
        msg.tool_calls = [{
            "id": f"call_{self.responses_served}",
            "name": self._tool_name,
            "args": dict(self._args),
        }]
        return msg


def _state(codebase: Path) -> AgentState:
    return {
        "request": "Add a Tag resource",
        "plan": [],
        "sprint_contract": [{"id": "c1", "description": "do the thing", "status": "FAIL", "evidence": ""}],
        "execution_trace": [],
        "code_diff": "",
        "eval_feedback": None,
        "retry_count": 0,
        "task_id": "stall-test",
        "codebase_path": str(codebase),
        "sprint_workspace": "",
        "current_sprint": 1,
        "final_verdict": None,
        "error": None,
    }


async def test_overlapping_tasks_keep_write_counts_and_budgets_separate(tmp_path: Path):
    source = _make_codebase(tmp_path / "source")
    paused, resume = asyncio.Event(), asyncio.Event()

    class Interleaved(_ScriptedLLM):
        async def chat(self, messages, **kwargs):
            if not paused.is_set():
                if not self.responses_served:
                    return await super().chat(messages, **kwargs)
                paused.set()
                await resume.wait()
            return AIMessage(content="done")

    llm = Interleaved("write_file", {"path": "first.py", "content": "answer = 42\n"})
    agent = GeneratorAgent(llm)
    with task_workspace_scope():
        first = asyncio.create_task(agent.execute({**_state(source), "task_id": "first"}))
        await asyncio.wait_for(paused.wait(), 3)
        try:
            second = await agent.execute({**_state(source), "task_id": "second"})
        finally:
            resume.set()
        written = await first
        assert written["writes_completed"] == 1
        assert written["generator_stuck"] is False
        assert second["writes_completed"] == 0
        assert second["generator_stuck"] is True


async def test_token_budget_charges_only_this_attempt(tmp_path: Path):
    class Metered(_ScriptedLLM):
        async def chat(self, messages, **kwargs):
            message = await super().chat(messages, **kwargs)
            message.usage_metadata = {"input_tokens": 2, "output_tokens": 3, "total_tokens": 5}
            return message

    llm = Metered("write_file", {"path": "value.py", "content": "value = 1\n"})
    agent = GeneratorAgent(llm)
    agent.loop_controller.token_budget = 10
    with task_workspace_scope():
        result = await agent.execute(_state(_make_codebase(tmp_path / "repo")))
    # The fake client reports 100 total tokens per request across roles.
    assert llm.total_tokens_used == 200
    assert result["loop_stop_reason"] == "token_budget"
    assert result["writes_completed"] == 2


async def test_failed_write_is_not_counted_as_progress(tmp_path: Path, monkeypatch):
    async def fail_write(*args):
        raise OSError("write failed")

    llm = _ScriptedLLM("write_file", {"path": "value.py", "content": "value = 1\n"})
    agent = GeneratorAgent(llm)
    monkeypatch.setattr(agent, "_execute_tool_raw", fail_write)
    with task_workspace_scope():
        result = await agent.execute(_state(_make_codebase(tmp_path / "repo")))
    assert result["writes_completed"] == 0
    assert result["generator_stuck"] is True


async def test_read_only_loop_stops_early_and_reports_stuck(tmp_path: Path):
    """A Generator that only ever reads must abort early, not exhaust its budget."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _ScriptedLLM("read_file", {"path": "src/models/note.py"})
    agent = GeneratorAgent(llm)

    result = await agent.execute(_state(codebase))

    assert result["writes_completed"] == 0
    assert result["generator_stuck"] is True
    assert result["loop_stop_reason"] == "stuck"

    # The loop must give up as soon as it is provably spinning:
    # repeat_threshold successful calls, then stuck_block_threshold blocked ones.
    expected_iterations = agent.loop_controller.repeat_threshold + agent.loop_controller.stuck_block_threshold
    assert llm.responses_served <= expected_iterations + 1
    assert llm.responses_served < settings.MAX_ITERATIONS


async def test_stalled_loop_records_abort_evidence_in_trace(tmp_path: Path):
    """The trace must explain why the loop stopped, not just stop silently."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _ScriptedLLM("read_file", {"path": "src/models/note.py"})
    agent = GeneratorAgent(llm)

    result = await agent.execute(_state(codebase))

    trace = result["execution_trace"]
    assert trace, "trace must not be empty"
    assert trace[-1]["tool_name"] == "loop_aborted"
    assert "no progress" in trace[-1]["result"]

    blocked = [e for e in trace if e["result"].startswith("BLOCKED")]
    assert blocked, "the repeated read should have been blocked at least once"
    # The message must be actionable, not a bare "try something else".
    assert "write_file" in blocked[0]["result"]


async def test_repeated_identical_write_is_not_blocked(tmp_path: Path):
    """write_file is exempt from repeat detection: blocking it guarantees no progress."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _ScriptedLLM(
        "write_file",
        {"path": "src/models/tag.py", "content": "class Tag:\n    pass\n"},
    )
    agent = GeneratorAgent(llm)

    result = await agent.execute(_state(codebase))

    assert result["writes_completed"] > 1, "identical writes must not be blocked"
    assert result["generator_stuck"] is False
    blocked = [e for e in result["execution_trace"] if e["result"].startswith("BLOCKED")]
    assert not blocked


async def test_execution_trace_accumulates_across_attempts(tmp_path: Path):
    """Attempt N must not erase attempts 1..N-1 (缺陷 13)."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _ScriptedLLM("read_file", {"path": "src/models/note.py"})
    agent = GeneratorAgent(llm)

    first = await agent.execute(_state(codebase))
    first_len = len(first["execution_trace"])

    # Simulate a retry: feed the previous state back in.
    retry_state = dict(first)
    retry_state["retry_count"] = 1
    second = await agent.execute(retry_state)

    assert len(second["execution_trace"]) > first_len, "earlier attempts were overwritten"
    assert second["execution_trace"][:first_len] == first["execution_trace"]
