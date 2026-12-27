"""Tests for Generator read efficiency: workspace manifest + read reuse.

Background (docs/ratchet-log.md, Generator efficiency observation): the
2026-10-04 real runs spent most tool calls reading — one attempt read 27
files for 7 writes, re-reading the same files until the iteration budget
ran out exactly when it reached the error it needed to fix. Two mechanisms
address the harness side of that waste:

1. A workspace file manifest in the prompt, so discovering the tree costs
   no tool calls (and the ablation's no-guides arm does not get it).
2. Per-attempt read-result reuse: an identical read of an unchanged file
   returns the earlier result; any successful write invalidates the whole
   cache; errors are never cached.

The repeat-detection brake (3 identical calls -> BLOCKED) is unchanged and
still pinned by test_generator_stall.py; reuse only saves the executions
in between.
"""

from __future__ import annotations

from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

import src.tools.code_ops  # noqa: F401  (registers search_code)
from src.agents.generator import GeneratorAgent
from src.harness.ablation.profiles import PROFILES
from src.tools.registry import registry
from src.workflow.state import AgentState

CONVENTIONS = "# Conventions\n\n- Use snake_case\n"


def _make_codebase(root: Path) -> Path:
    (root / "src" / "models").mkdir(parents=True)
    (root / "src" / "models" / "note.py").write_text("class Note:\n    pass\n", encoding="utf-8")
    (root / "src" / "models" / "other.py").write_text("class Other:\n    pass\n", encoding="utf-8")
    (root / "CONVENTIONS.md").write_text(CONVENTIONS, encoding="utf-8")
    return root


class _SequenceLLM:
    """Fake LLM replaying a scripted sequence of tool calls, then finishing."""

    def __init__(self, script: list[dict | None]) -> None:
        self._script = list(script)
        self.total_tokens_used = 0
        self.responses_served = 0
        self.prompts: list[str] = []

    def build_messages(self, system: str, user: str) -> list:
        self.prompts.append(system + "\n" + user)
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


def _state(codebase: Path, **extra) -> AgentState:
    state: AgentState = {
        "request": "Add a Tag resource",
        "plan": [],
        "sprint_contract": [{"id": "c1", "description": "do the thing", "status": "FAIL", "evidence": ""}],
        "execution_trace": [],
        "code_diff": "",
        "eval_feedback": None,
        "retry_count": 0,
        "task_id": "efficiency-test",
        "codebase_path": str(codebase),
        "sprint_workspace": "",
        "current_sprint": 1,
        "final_verdict": None,
        "error": None,
    }
    state.update(extra)
    return state


def _counting_execute(monkeypatch) -> list[str]:
    """Wrap registry.execute to record which tools actually executed."""
    calls: list[str] = []
    original = registry.execute

    async def counting(name, **kwargs):
        calls.append(name)
        return await original(name, **kwargs)

    monkeypatch.setattr(registry, "execute", counting)
    return calls


# ---------------------------------------------------------------------------
# Workspace manifest
# ---------------------------------------------------------------------------


def test_workspace_manifest_lists_files_and_skips_secrets_and_caches(tmp_path: Path):
    (tmp_path / "src" / "models").mkdir(parents=True)
    (tmp_path / "src" / "models" / "note.py").write_text("x", encoding="utf-8")
    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "junk.pyc").write_bytes(b"x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("x", encoding="utf-8")
    (tmp_path / ".env").write_text("TOKEN=1", encoding="utf-8")
    (tmp_path / "id_rsa").write_text("PRIVATE", encoding="utf-8")

    manifest = GeneratorAgent._workspace_manifest(str(tmp_path))
    assert "src/models/note.py" in manifest
    assert ".env" not in manifest
    assert "id_rsa" not in manifest
    assert "__pycache__" not in manifest
    assert ".git" not in manifest


def test_workspace_manifest_caps_entries_with_omitted_count(tmp_path: Path):
    for i in range(10):
        (tmp_path / f"f{i}.py").write_text("x", encoding="utf-8")
    manifest = GeneratorAgent._workspace_manifest(str(tmp_path))
    # Default cap is 200, so use the class knob directly for a small tree.
    original = GeneratorAgent.MANIFEST_MAX_ENTRIES
    GeneratorAgent.MANIFEST_MAX_ENTRIES = 3
    try:
        capped = GeneratorAgent._workspace_manifest(str(tmp_path))
    finally:
        GeneratorAgent.MANIFEST_MAX_ENTRIES = original
    assert capped.count("\n") == 3  # 3 entries + omitted-count line
    assert "7 more files not shown" in capped
    assert manifest.count("\n") == 9


async def test_manifest_is_injected_into_generator_prompt(tmp_path: Path):
    codebase = _make_codebase(tmp_path / "toy")
    llm = _SequenceLLM([None])
    agent = GeneratorAgent(llm)
    result = await agent.execute(_state(codebase))
    assert result["loop_stop_reason"] == "final_response"
    prompt = llm.prompts[0]
    assert "Workspace files (already known" in prompt
    assert "src/models/note.py" in prompt
    assert "src/models/other.py" in prompt


async def test_manifest_omitted_in_no_guides_ablation_arm(tmp_path: Path):
    """The bare arm must not silently receive a guide the full arm gets."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _SequenceLLM([None])
    agent = GeneratorAgent(llm)
    bare = PROFILES[0]
    request = "Add a resource named LabNotebook with a starred flag"
    await agent.execute(_state(codebase, ablation_profile=bare, request=request))
    prompt = llm.prompts[0]
    assert request in prompt
    assert "Workspace files (already known" not in prompt
    assert "Use snake_case" not in prompt
    assert "do the thing" not in prompt
    assert "CONVENTIONS.md" not in prompt


def test_docker_seed_metadata_cannot_appear_as_a_code_change(tmp_path: Path):
    source = _make_codebase(tmp_path / "source")
    workspace = _make_codebase(tmp_path / "workspace")
    (workspace / ".agentforge-seed.json").write_text('{"x": "harness-only"}', encoding="utf-8")
    agent = GeneratorAgent(_SequenceLLM([]))
    assert agent._compute_diff(str(workspace), str(source)) == "(no changes)"
    (workspace / "added.py").write_text("new = 1\n", encoding="utf-8")
    diff = agent._compute_diff(str(workspace), str(source))
    assert "added.py" in diff and ".agentforge-seed.json" not in diff and "harness-only" not in diff


# ---------------------------------------------------------------------------
# Read-result reuse
# ---------------------------------------------------------------------------


def test_read_cache_key_normalises_argument_types():
    key = GeneratorAgent._read_cache_key
    assert key("read_file", {"path": "/a.py", "offset": 4}) != key("read_file", {"path": "/a.py"})
    assert key("read_file", {"path": "/a.py", "offset": "0"}) == key("read_file", {"path": "/a.py"})
    assert key("read_file", {"path": "/a.py"}) == key("read_file", {"path": "/a.py"})
    assert key("list_directory", {"path": "/d", "max_depth": "2"}) == key(
        "list_directory", {"path": "/d", "max_depth": 2}
    )
    assert key("search_code", {"path": "/d", "pattern": "x"}) != key(
        "search_code", {"path": "/d", "pattern": "y"}
    )
    assert key("write_file", {"path": "/a.py"}) is None
    assert key("run_tests", {"path": "/d"}) is None


async def test_read_only_attempt_gets_a_budget_reminder(tmp_path):
    repo = _make_codebase(tmp_path / "toy")
    llm = _SequenceLLM([{"tool": "read_file", "args": {"path": "src/models/note.py"}}, None])
    prompts = []
    reply = llm.chat

    async def capture(messages, **kwargs):
        prompts.append(messages[-1].content)
        return await reply(messages, **kwargs)

    llm.chat = capture
    agent = GeneratorAgent(llm)
    agent.loop_controller.max_iterations = 2
    await agent.execute(_state(repo))
    assert "no files written" in prompts[1]


async def test_identical_read_is_served_from_cache(tmp_path: Path, monkeypatch):
    codebase = _make_codebase(tmp_path / "toy")
    calls = _counting_execute(monkeypatch)
    llm = _SequenceLLM([
        {"tool": "read_file", "args": {"path": "src/models/note.py"}},
        {"tool": "read_file", "args": {"path": "src/models/note.py"}},
        None,
    ])
    agent = GeneratorAgent(llm)
    result = await agent.execute(_state(codebase))

    assert result["loop_stop_reason"] == "final_response"
    assert calls.count("read_file") == 1  # second read never executed
    reads = [e for e in result["execution_trace"] if e["tool_name"] == "read_file"]
    assert len(reads) == 2
    assert reads[0]["result"] == reads[1]["result"]
    assert "class Note" in reads[0]["result"]


async def test_write_invalidates_read_cache(tmp_path: Path, monkeypatch):
    codebase = _make_codebase(tmp_path / "toy")
    calls = _counting_execute(monkeypatch)
    llm = _SequenceLLM([
        {"tool": "read_file", "args": {"path": "src/models/note.py"}},
        {"tool": "write_file", "args": {"path": "src/models/note.py", "content": "class Note:\n    marker = 1\n"}},
        {"tool": "read_file", "args": {"path": "src/models/note.py"}},
        None,
    ])
    agent = GeneratorAgent(llm)
    result = await agent.execute(_state(codebase))

    assert calls.count("read_file") == 2  # re-read after write really executed
    reads = [e for e in result["execution_trace"] if e["tool_name"] == "read_file"]
    assert "marker = 1" in reads[1]["result"]


async def test_read_errors_are_not_cached(tmp_path: Path, monkeypatch):
    codebase = _make_codebase(tmp_path / "toy")
    calls = _counting_execute(monkeypatch)
    llm = _SequenceLLM([
        {"tool": "read_file", "args": {"path": "src/models/missing.py"}},
        {"tool": "read_file", "args": {"path": "src/models/missing.py"}},
        None,
    ])
    agent = GeneratorAgent(llm)
    result = await agent.execute(_state(codebase))

    assert calls.count("read_file") == 2
    reads = [e for e in result["execution_trace"] if e["tool_name"] == "read_file"]
    assert all(r["result"].startswith("Error:") for r in reads)


async def test_different_reads_are_not_confused(tmp_path: Path, monkeypatch):
    codebase = _make_codebase(tmp_path / "toy")
    calls = _counting_execute(monkeypatch)
    llm = _SequenceLLM([
        {"tool": "read_file", "args": {"path": "src/models/note.py"}},
        {"tool": "read_file", "args": {"path": "src/models/other.py"}},
        None,
    ])
    agent = GeneratorAgent(llm)
    result = await agent.execute(_state(codebase))

    assert calls.count("read_file") == 2
    reads = [e for e in result["execution_trace"] if e["tool_name"] == "read_file"]
    assert "class Note" in reads[0]["result"]
    assert "class Other" in reads[1]["result"]
