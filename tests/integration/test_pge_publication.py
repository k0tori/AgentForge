"""A scripted model drives the real graph, tools, sensors and Git publisher."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from langchain_core.messages import AIMessage

from src.agents.generator import GeneratorAgent
from src.agents.planner import MANDATORY_CRITERIA
from src.config import settings
from src.harness.evaluation.rubric import EVAL_DIMENSIONS
from src.harness.publish_guard import PublishRejectedError
from src.harness.workspace import SprintWorkspace, task_workspace_scope
from src.llm.client import LLMClient
from src.workflow.graph import run_task


def _git(repo, *args):
    return subprocess.check_output(
        ["git", "-c", "user.email=test@local", "-c", "user.name=test", "-c", "commit.gpgsign=false", *args],
        cwd=repo, text=True,
    ).strip()


@pytest.fixture
def source(tmp_path, monkeypatch):
    repo = tmp_path / "source"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    (repo / "test_base.py").write_text("def test_base():\n    assert True\n")
    _git(repo, "add", "test_base.py")
    _git(repo, "commit", "-m", "base")
    (repo / "notes.txt").write_text("uncommitted")
    monkeypatch.setattr("src.workflow.preflight.has_model_credential", lambda: True)
    monkeypatch.setattr("src.retrieval.indexer.storage_available", AsyncMock(return_value=False))
    monkeypatch.setattr(settings, "MAX_SPRINT_RETRIES", 1)
    return repo


def _plan(*names):
    return AIMessage(content=json.dumps({"plan": [
        {"id": n, "description": name, "criteria": [{"id": name, "description": name}]}
        for n, name in enumerate(names, start=1)
    ]}))


def _write(path, content):
    return AIMessage(content="", tool_calls=[{
        "id": str(uuid.uuid4()), "name": "write_file", "args": {"path": path, "content": content},
    }])


def _judge(name, *, final=False, status="PASS"):
    ids = [name] + ([m["id"] for m in MANDATORY_CRITERIA] if final else [])
    return AIMessage(content=json.dumps({
        "criteria_results": [{"id": cid, "status": status, "evidence": "checked"} for cid in ids],
        "dimension_scores": {d.name: 95 for d in EVAL_DIMENSIONS},
    }))


def _script(monkeypatch, *answers):
    chat = AsyncMock(side_effect=answers)
    monkeypatch.setattr(LLMClient, "chat", chat)
    return chat


@pytest.mark.parametrize(("configured", "experiment"), [(20, None), (20, 100), (100, 20), (0, 20)])
async def test_task_token_limit_survives_role_changes_and_cannot_be_raised(source, monkeypatch, configured, experiment):
    monkeypatch.setattr(settings, "TASK_TOKEN_BUDGET", configured)
    plan = _plan("create")
    write = _write("added.py", "value = 1\n")
    for call in (plan, write):
        call.usage_metadata = {"input_tokens": 8, "output_tokens": 2, "total_tokens": 10}
    model = _script(monkeypatch, plan, write, AIMessage(content="must never be called"))
    result = await run_task("create a file", str(source), max_total_tokens=experiment)
    assert result["error_code"] == "model_budget_exhausted"
    assert result["final_verdict"] == "FAIL" and not result.get("result_branch")
    assert result["cost_breakdown"]["total"]["tokens"] == result["cost_breakdown"]["total"]["budget_tokens"] == 20
    assert result["structured_trace"]["summary"]["total_tokens"] == 20
    assert model.await_count == 2
    assert not (source / "added.py").exists() and _git(source, "branch", "--list", "agentforge/*") == ""


async def test_no_change_never_becomes_a_successful_result_even_if_judge_passes(source, monkeypatch):
    _script(monkeypatch, _plan("create"), AIMessage(content="done"), _judge("create", final=True))
    state = await run_task("create a file", str(source))
    assert state["final_verdict"] == "FAIL"
    assert state["error_code"] == "publish_rejected"
    assert not state["result_branch"]
    assert _git(source, "branch", "--list", "agentforge/*") == ""
    assert not Path(state["sprint_workspace"]).exists()


def test_only_ignored_files_leave_no_result_ref(source):
    (source / ".gitignore").write_text("ignored.txt\n")
    _git(source, "add", ".gitignore")
    _git(source, "commit", "-m", "ignore temporary file")
    before = _git(source, "rev-parse", "HEAD")
    with task_workspace_scope():
        ws = SprintWorkspace(str(source), "ignored", 1)
        tree = Path(ws.create())
        (tree / "ignored.txt").write_text("this will not become part of a commit")
        with pytest.raises(PublishRejectedError, match="No tracked changes"):
            ws.publish()
    assert _git(source, "rev-parse", "HEAD") == before
    assert _git(source, "branch", "--list", "agentforge/*") == ""
    assert len(_git(source, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("correct", [True, False])
async def test_two_sprints_only_publish_the_combined_verified_tree(source, monkeypatch, tmp_path, correct):
    original_head = _git(source, "rev-parse", "HEAD")
    before = _git(source, "status", "--porcelain")
    target = 3 if correct else 9
    script = _script(
        monkeypatch,
        _plan("implementation", "tests"),
        _write("calc.py", "def add(a, b):\n    return a + b\n"),
        AIMessage(content="done"),
        _judge("implementation"),
        _write("test_calc.py", f"from calc import add\n\n\ndef test_add():\n    assert add(1, 2) == {target}\n"),
        AIMessage(content="done"),
        _judge("tests", final=True),
    )
    result = await run_task("add two integers", str(source))
    assert script.await_count == 7, result.get("error")
    assert result["current_sprint"] == 2
    assert not Path(result["sprint_workspace"]).exists()
    assert _git(source, "status", "--porcelain") == before
    assert _git(source, "rev-parse", "HEAD") == original_head
    assert _git(source, "branch", "--show-current") == "main"
    assert (source / "notes.txt").read_text() == "uncommitted"
    branch = f"agentforge/{result['task_id']}"
    if not correct:
        assert result["final_verdict"] == "FAIL"
        assert not result["sensors_passed"]
        assert any(issue["criterion_id"] == "mandatory-tests-pass" for issue in result["evidence_issues"])
        assert _git(source, "branch", "--list", branch) == ""
        return
    assert result["final_verdict"] == "PASS", result.get("error")
    assert result["result_branch"] == branch
    assert _git(source, "diff", "--name-only", "HEAD", branch).splitlines() == ["calc.py", "test_calc.py"]
    assert "calc.py" in result["code_diff"] and "test_calc.py" in result["code_diff"]
    checkout = tmp_path / "verify"
    _git(source, "worktree", "add", "--detach", str(checkout), branch)
    try:
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-q"], cwd=checkout, capture_output=True, text=True, timeout=60,
        )
        assert run.returncode == 0 and "2 passed" in run.stdout, run.stdout + run.stderr
    finally:
        _git(source, "worktree", "remove", "--force", str(checkout))


async def test_replan_discards_intermediate_changes_and_preserves_external_edits(source, monkeypatch):
    answers = iter([
        _plan("draft", "stalled"),
        _write("draft.py", "value = 1\n"), AIMessage(content="done"), _judge("draft"),
        AIMessage(content="stuck"), _judge("stalled", final=True, status="FAIL"),
        _plan("revised"),
        _write("revised.py", "value = 2\n"), AIMessage(content="done"), _judge("revised", final=True),
    ])

    async def answer(*args, **kwargs):
        response = next(answers)
        if response.content == "stuck":
            (source / "notes.txt").write_text("developer edit during task")
            (source / "external.py").write_text("value = 3\n")
        return response

    monkeypatch.setattr(LLMClient, "chat", answer)
    result = await run_task("start over", str(source))
    assert result.get("replan_count") == 1, result.get("error")
    assert result["final_verdict"] == "PASS", result.get("error")
    assert (source / "notes.txt").read_text() == "developer edit during task"
    assert (source / "external.py").read_text() == "value = 3\n"
    assert not (source / "draft.py").exists()
    assert _git(source, "diff", "--name-only", "HEAD", result["result_branch"]) == "revised.py"
    assert "draft.py" not in result["code_diff"] and "external.py" not in result["code_diff"]


async def test_cancel_inside_generation_cleans_up_snapshot_and_workspace(source, monkeypatch):
    started = asyncio.Event()
    created = []
    create = SprintWorkspace.create

    def track(workspace, **kwargs):
        path = create(workspace, **kwargs)
        created.extend((workspace.origin_path(), Path(path)))
        return path

    async def answer(*args, **kwargs):
        if not kwargs.get("tools"):
            return _plan("draft")
        started.set()
        await asyncio.Future()

    monkeypatch.setattr(SprintWorkspace, "create", track)
    monkeypatch.setattr(LLMClient, "chat", answer)
    task = asyncio.create_task(run_task("stop here", str(source)))
    await asyncio.wait_for(started.wait(), 10)
    assert len(created) == 2 and all(p.is_dir() for p in created)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(p.exists() for p in created)
    assert _git(source, "branch", "--list", "agentforge/*") == ""


def test_docker_retry_reuses_executor_assigned_directory(source, monkeypatch, tmp_path):
    root = tmp_path / "attempts"
    root.mkdir()
    monkeypatch.setattr(settings, "SANDBOX_WORKSPACE_ROOT", str(root))
    monkeypatch.setattr(settings, "SANDBOX_MODE", "docker")
    prepared = []

    def prepare():
        path = root / uuid.uuid4().hex
        prepared.append(path)
        path.mkdir()
        return path.name

    monkeypatch.setattr("src.harness.sandbox.client.prepare", prepare)
    generator = GeneratorAgent(LLMClient())
    state = {"task_id": str(uuid.uuid4()), "codebase_path": str(source), "current_sprint": 1}
    with task_workspace_scope():
        path = Path(generator._create_sprint_workspace(state))
        (path / "draft.py").write_text("value = 1")
        state.update({"sprint_workspace": str(path), "retry_count": 1})
        assert generator._create_sprint_workspace(state) == str(path)
        assert prepared == [path]
        assert (path / "draft.py").read_text() == "value = 1"
        (path / "draft.py").unlink()
        assert not (path / ".agentforge-seed.json").exists()
        path.rename(root / "removed")
        with pytest.raises(FileNotFoundError):
            generator._create_sprint_workspace(state)


def test_docker_publication_uses_private_seed_even_if_manifest_name_is_reused(source, monkeypatch, tmp_path):
    root = tmp_path / "attempts"
    root.mkdir()
    monkeypatch.setattr(settings, "SANDBOX_WORKSPACE_ROOT", str(root))
    monkeypatch.setattr(settings, "SANDBOX_MODE", "docker")
    attempt = root / uuid.uuid4().hex
    attempt.mkdir()
    monkeypatch.setattr("src.harness.sandbox.client.prepare", lambda: attempt.name)
    with task_workspace_scope():
        ws = SprintWorkspace(str(source), "private-seed", 1)
        path = Path(ws.create())
        seed = ws._seed_path
        assert seed.is_file() and not seed.is_relative_to(root)
        assert not (path / ".agentforge-seed.json").exists()
        (path / ".agentforge-seed.json").write_text("{}")
        (path / "added.py").write_text("ok = True\n")
        publishing = SprintWorkspace(str(source), "private-seed", 2)
        publishing.path = path
        assert publishing._seed_path == seed
        branch = publishing.publish()
        assert _git(source, "diff", "--name-only", "HEAD", branch) == "added.py"
    assert not seed.exists() and not list(path.iterdir())


def test_preexisting_result_ref_is_never_reset(source):
    with task_workspace_scope():
        workspace = SprintWorkspace(str(source), "already-used", 1)
        path = Path(workspace.create())
        (path / "first.py").write_text("value = 1\n")
        branch = workspace.publish()
        previous = _git(source, "rev-parse", branch)
        (path / "second.py").write_text("value = 2\n")
        with pytest.raises(PublishRejectedError):
            workspace.publish()
        assert _git(source, "rev-parse", branch) == previous
