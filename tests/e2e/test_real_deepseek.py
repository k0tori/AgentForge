"""End-to-end test with REAL DeepSeek API calls.

This test exercises the complete PGE loop (Planner → Generator → Evaluator)
against the live DeepSeek API.  Every LLM call, every tool execution, every
pytest/ruff run is real.

Requirements:
- DEEPSEEK_API_KEY must already be present (environment or .env)
- Internet connectivity to api.deepseek.com
- Docker Compose with the isolated executor

The whole directory is **skipped** when no credential is already present — see
`tests/e2e/conftest.py`.  Nothing here asks for a key, writes one, or falls back
to another model.  This is the real-model smoke; it is reported separately from
the deterministic closed loop and must not be read as evidence for it.

Run with:
    python scripts/run_live_smoke.py
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
import pytest_asyncio

from src.config import settings
from src.harness.ablation.fixture import checkout_result, copy_fixture
from src.harness.ablation.measure import measure_codebase, measure_tag_api
from src.harness.observability.cost import CostTracker
from src.harness.sandbox.protocol import NAME_RE
from src.llm.client import LLMClient
from src.workflow.graph import run_task
from src.workflow.state import AgentState

# `integration` keeps this out of `pytest -m "not integration"`.
# `real_model` is what the smoke job selects and reports on.
pytestmark = [pytest.mark.integration, pytest.mark.real_model]

# Timeout for the full PGE loop (seconds).  Override via env var.
E2E_TIMEOUT = int(os.environ.get("E2E_TIMEOUT", "540"))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_toy_repo(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Copy toy-repo to a temp directory so the test doesn't pollute the real codebase."""
    src = Path(__file__).parent.parent.parent / "toy-repo"
    dst = tmp_path_factory.mktemp("pre-tag") / "toy-repo"
    return copy_fixture(src, dst, pre_tag=True)


@pytest.fixture
def real_llm_client() -> LLMClient:
    """Create a real LLMClient that calls DeepSeek."""
    return LLMClient()


class TestPlannerSmoke:
    """Smoke tests that only exercise the Planner with the real API."""

    @pytest.mark.asyncio
    @pytest.mark.timeout(120)
    async def test_planner_returns_valid_json(self, real_llm_client: LLMClient, live_toy_repo: Path):
        """Planner should return parseable plan + sprint_contract from the real LLM."""
        from src.agents.planner import PlannerAgent

        state: AgentState = {
            "request": "Add a Tag resource following existing patterns",
            "cost_tracker": CostTracker(),
            "plan": [],
            "sprint_contract": [],
            "execution_trace": [],
            "code_diff": "",
            "eval_feedback": None,
            "retry_count": 0,
            "task_id": "smoke-planner",
            "codebase_path": str(live_toy_repo),
            "sprint_workspace": "",
            "current_sprint": 1,
            "final_verdict": None,
            "error": None,
        }

        planner = PlannerAgent(real_llm_client)
        result = await planner.execute(state)

        # Should not error
        assert result.get("error") is None, f"Planner errored: {result.get('error')}"

        # Should produce a plan
        assert len(result["plan"]) > 0, "Planner returned empty plan"
        for step in result["plan"]:
            assert "id" in step
            assert "description" in step
            assert isinstance(step.get("dependencies"), list)

        # Should produce a contract with all criteria starting as FAIL
        assert len(result["sprint_contract"]) > 0, "Planner returned empty contract"
        for criterion in result["sprint_contract"]:
            assert "id" in criterion
            assert "description" in criterion
            assert criterion["status"] == "FAIL", "Criteria must start as FAIL"
        usage = state["cost_tracker"].get_breakdown()["total"]
        assert usage["tokens"] == real_llm_client.total_tokens_used > 0
        print("REAL_PLANNER_VERIFIED", usage)


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def live_task(live_toy_repo: Path) -> AgentState:
    """One real PGE invocation powers the trace and independent artifact checks."""
    if settings.SANDBOX_MODE.strip().lower() != "docker":
        pytest.fail("Generated code requires the Docker executor. Run python scripts/run_live_smoke.py")
    assert not (live_toy_repo / "src/models/tag.py").exists()
    return await asyncio.wait_for(
        run_task(
            request=(
                "Add Tag CRUD following the existing Note patterns. Use POST and GET on /api/v1/tags/ "
                "and GET, PUT and DELETE on /api/v1/tags/{tag_id}. Reject duplicate names with 409, "
                "empty names with 422, and missing tags with 404. Add regression tests and keep Ruff clean."
            ),
            codebase_path=str(live_toy_repo),
        ),
        timeout=E2E_TIMEOUT,
    )


def _assert_workspace_discarded(path: Path) -> None:
    """The API can empty an attempt but cannot unlink it from the executor-owned root."""
    assert NAME_RE.fullmatch(path.name)
    assert path.parent.resolve() == Path(settings.SANDBOX_WORKSPACE_ROOT).resolve()
    assert not path.is_symlink()
    assert not path.exists() or (path.is_dir() and not any(path.iterdir()))


@pytest.mark.timeout(E2E_TIMEOUT + 60)
class TestFullPGEWithRealDeepSeek:
    def test_full_pge_loop(self, live_toy_repo: Path, live_task: AgentState):
        """A genuine escalation is a completed loop, but never a successful deliverable."""
        state = live_task
        assert state.get("sprint_contract")
        assert state.get("sprint_workspace")
        _assert_workspace_discarded(Path(state["sprint_workspace"]))
        if os.getenv("REQUIRE_SMOKE_RETRIEVAL") == "1":
            assert not state.get("degradations"), "Retrieval was requested but unavailable during generation"
        assert state["cost_breakdown"]["total"]["tokens"] > 0
        assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=live_toy_repo)
        assert not (live_toy_repo / "src/models/tag.py").exists()
        if state.get("error_code") == "evaluation_failed":
            assert state["final_verdict"] == "FAIL" and not state.get("result_branch")
            assert any(c["status"] == "FAIL" for c in state["sprint_contract"]) or not state["sensors_passed"]
            print("REAL_PGE_ESCALATED", state["cost_breakdown"]["total"])
            return

        assert not state.get("error"), state.get("error_code")
        assert state["final_verdict"] in {"PASS", "PASS_WITH_WARNINGS"}
        assert all(c["status"] == "PASS" for c in state["sprint_contract"])
        assert state["sensors_passed"]
        assert state["code_diff"] != "(no changes)" and ".agentforge-seed.json" not in state["code_diff"]
        branch = state["result_branch"]
        checkout = checkout_result(live_toy_repo, live_toy_repo.parent / "verify", state["task_id"], branch)
        changed = subprocess.check_output(["git", "diff", "--name-only", "HEAD", branch], cwd=live_toy_repo)
        assert changed.strip()
        measured = measure_codebase(str(checkout))
        assert measured["suite_passes"] and measured["mappers_ok"] and measured["lint_clean"], measured
        assert measured["suite"]["passed"] > 15
        api = measure_tag_api(str(checkout), relationships=False)
        assert api["ok"], api
        print("REAL_PGE_VERIFIED", measured["suite"], api, state["cost_breakdown"]["total"])
        print("REAL_PGE_DEGRADATIONS", [d["code"] for d in state.get("degradations", [])])

    def test_pge_loop_produces_meaningful_trace(self, live_task: AgentState):
        trace = live_task.get("execution_trace", [])
        assert trace, "No generator actions recorded"
        tools = {entry["tool_name"] for entry in trace}
        assert "read_file" in tools
        if live_task.get("result_branch"):
            assert "write_file" in tools
        for entry in trace:
            if entry["tool_name"] != "final_response":
                assert "args" in entry
            assert "result" in entry
        summary = live_task["structured_trace"]["summary"]
        assert summary["total_tokens"] == live_task["cost_breakdown"]["total"]["tokens"]
