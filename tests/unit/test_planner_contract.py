"""Tests for the mandatory-criteria gate and the sensor summary the Evaluator sees.

Background (docs/gap-closure-plan-2026-10-04.md, 缺陷 15):

Default-FAIL guarantees that every *listed* criterion starts as FAIL — it says
nothing about whether the list is complete.  On 2026-10-04 the Planner produced
ten purely structural criteria with no requirement that the code actually run.
The Evaluator marked all ten PASS and the harness merged a codebase that raised
ImportError on startup, while the independent test sensor was reporting
``passed: 0, failed: 0`` with exit code 4.

These tests pin down both halves of the fix.
"""

from __future__ import annotations

import json
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from src.agents.evaluator import _format_sensor_info
from src.agents.planner import MANDATORY_CRITERIA, PlannerAgent

CONVENTIONS = "# Conventions\n\n- Use snake_case\n"


class _JsonLLM:
    """A fake LLM client that returns a fixed JSON payload."""

    def __init__(self, payload: dict) -> None:
        self._payload = json.dumps(payload)
        self.total_tokens_used = 0

    def build_messages(self, system: str, user: str) -> list:
        return [SystemMessage(content=system), HumanMessage(content=user)]

    async def chat(self, messages, tools=None, tool_choice=None):  # noqa: ANN001, ARG002
        self.total_tokens_used += 100
        return AIMessage(content=self._payload)


def _make_codebase(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "main.py").write_text("app = None\n", encoding="utf-8")
    (root / "CONVENTIONS.md").write_text(CONVENTIONS, encoding="utf-8")
    return root


def _llm_payload(criteria: list[dict]) -> dict:
    return {
        "plan": [{"id": 1, "description": "do it", "dependencies": []}],
        "sprint_contract": criteria,
    }


def _state(codebase: Path) -> dict:
    return {"request": "Add a Tag resource", "codebase_path": str(codebase)}


async def test_mandatory_criteria_are_appended(tmp_path: Path):
    """Structural criteria alone must never be the whole contract."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _JsonLLM(_llm_payload([
        {"id": "c1", "description": "models/tag.py exists", "status": "FAIL", "evidence": ""},
    ]))
    agent = PlannerAgent(llm)

    result = await agent.execute(_state(codebase))
    ids = [c["id"] for c in result["sprint_contract"]]

    for mandatory in MANDATORY_CRITERIA:
        assert mandatory["id"] in ids, f"{mandatory['id']} was not enforced"
    assert "c1" in ids, "the Planner's own criteria must be kept"


async def test_mandatory_criteria_start_as_fail(tmp_path: Path):
    """Default-FAIL applies to the enforced criteria too."""
    codebase = _make_codebase(tmp_path / "toy")
    llm = _JsonLLM(_llm_payload([
        {"id": "c1", "description": "something", "status": "PASS", "evidence": "claimed"},
    ]))
    agent = PlannerAgent(llm)

    result = await agent.execute(_state(codebase))

    assert result["sprint_contract"], "contract must not be empty"
    for c in result["sprint_contract"]:
        assert c["status"] == "FAIL", f"{c['id']} did not start as FAIL"
        assert c["evidence"] == ""


async def test_mandatory_criteria_are_not_duplicated(tmp_path: Path):
    """If the LLM already used the reserved ids, they are not added twice."""
    codebase = _make_codebase(tmp_path / "toy")
    criteria = [dict(m) for m in MANDATORY_CRITERIA]
    llm = _JsonLLM(_llm_payload(criteria))
    agent = PlannerAgent(llm)

    result = await agent.execute(_state(codebase))
    ids = [c["id"] for c in result["sprint_contract"]]

    assert len(ids) == len(set(ids)), "duplicate criterion ids"
    actual = {c["id"]: c["verification"] for c in result["sprint_contract"]}
    assert actual == {m["id"]: m["verification"] for m in MANDATORY_CRITERIA}


def test_reserved_ids_cannot_replace_verification_and_bound_tests_survive_collapse():
    plan = PlannerAgent(_JsonLLM({}))._build_plan({
        "sprint_contract": [
            {"id": "mandatory-tests-pass", "description": "override", "verification": {"type": "inspection"}},
            {"id": "specific", "description": "rule", "verification": {"type": "tests", "node_ids": ["test_a::ok"]}},
        ]
    })
    checks = {c["id"]: c["verification"] for c in plan[0]["criteria"]}
    assert checks["mandatory-tests-pass"] == {"type": "suite"}
    assert checks["specific"] == {"type": "tests", "node_ids": ["test_a::ok"]}


async def test_mandatory_criteria_survive_the_cap(tmp_path: Path):
    """The 10-criterion cap applies to the LLM's list; the gate is added on top."""
    codebase = _make_codebase(tmp_path / "toy")
    many = [
        {"id": f"c{i}", "description": f"criterion {i}", "status": "FAIL", "evidence": ""}
        for i in range(1, 13)
    ]
    llm = _JsonLLM(_llm_payload(many))
    agent = PlannerAgent(llm)

    result = await agent.execute(_state(codebase))
    ids = [c["id"] for c in result["sprint_contract"]]

    assert "c10" in ids
    assert "c11" not in ids, "the LLM list must still be capped"
    for mandatory in MANDATORY_CRITERIA:
        assert mandatory["id"] in ids


# ---------------------------------------------------------------------------
# Per-sprint contracts (缺陷 1)
# ---------------------------------------------------------------------------


def _multi_sprint_payload() -> dict:
    return {
        "plan": [
            {
                "id": 1,
                "description": "models",
                "dependencies": [],
                "criteria": [{"id": "s1c1", "description": "Tag model exists"}],
            },
            {
                "id": 2,
                "description": "schemas",
                "dependencies": [1],
                "criteria": [{"id": "s2c1", "description": "Tag schemas exist"}],
            },
            {
                "id": 3,
                "description": "router",
                "dependencies": [2],
                "criteria": [{"id": "s3c1", "description": "Tag router exists"}],
            },
        ],
    }


async def test_each_sprint_keeps_its_own_criteria(tmp_path: Path):
    """A sprint's criteria must not leak into other sprints."""
    codebase = _make_codebase(tmp_path / "toy")
    agent = PlannerAgent(_JsonLLM(_multi_sprint_payload()))

    result = await agent.execute(_state(codebase))
    plan = result["plan"]

    assert [s["id"] for s in plan] == [1, 2, 3]
    assert [c["id"] for c in plan[0]["criteria"]] == ["s1c1"]
    assert [c["id"] for c in plan[1]["criteria"]] == ["s2c1"]
    assert [c["id"] for c in plan[2]["criteria"]][:1] == ["s3c1"]


async def test_current_contract_is_only_the_first_sprint(tmp_path: Path):
    """sprint_contract must describe the CURRENT sprint, not the whole plan."""
    codebase = _make_codebase(tmp_path / "toy")
    agent = PlannerAgent(_JsonLLM(_multi_sprint_payload()))

    result = await agent.execute(_state(codebase))

    assert result["total_sprints"] == 3
    assert result["current_sprint"] == 1
    assert [c["id"] for c in result["sprint_contract"]] == ["s1c1"]


async def test_mandatory_criteria_go_to_the_final_sprint(tmp_path: Path):
    """Intermediate sprints may leave the project mid-flight; only the last must gate."""
    codebase = _make_codebase(tmp_path / "toy")
    agent = PlannerAgent(_JsonLLM(_multi_sprint_payload()))

    result = await agent.execute(_state(codebase))
    plan = result["plan"]

    first_ids = {c["id"] for c in plan[0]["criteria"]}
    last_ids = {c["id"] for c in plan[-1]["criteria"]}

    for mandatory in MANDATORY_CRITERIA:
        assert mandatory["id"] not in first_ids
        assert mandatory["id"] in last_ids


async def test_sprint_ids_are_normalised_and_dependencies_remapped(tmp_path: Path):
    """Non-sequential ids would silently match nothing in the Generator."""
    codebase = _make_codebase(tmp_path / "toy")
    payload = {
        "plan": [
            {"id": 10, "description": "a", "dependencies": [],
             "criteria": [{"id": "a1", "description": "x"}]},
            {"id": 30, "description": "b", "dependencies": [10],
             "criteria": [{"id": "b1", "description": "y"}]},
        ],
    }
    agent = PlannerAgent(_JsonLLM(payload))

    result = await agent.execute(_state(codebase))
    plan = result["plan"]

    assert [s["id"] for s in plan] == [1, 2]
    assert plan[1]["dependencies"] == [1], "dependency ids must follow the renumbering"


async def test_plan_collapses_to_one_sprint_when_a_sprint_lacks_criteria(tmp_path: Path):
    """An empty contract is unsatisfiable by construction, so the split is refused."""
    codebase = _make_codebase(tmp_path / "toy")
    payload = {
        "plan": [
            {"id": 1, "description": "models", "dependencies": [],
             "criteria": [{"id": "s1c1", "description": "Tag model exists"}]},
            {"id": 2, "description": "schemas", "dependencies": [1]},  # no criteria
        ],
    }
    agent = PlannerAgent(_JsonLLM(payload))

    result = await agent.execute(_state(codebase))

    assert result["total_sprints"] == 1
    ids = {c["id"] for c in result["sprint_contract"]}
    assert "s1c1" in ids
    for mandatory in MANDATORY_CRITERIA:
        assert mandatory["id"] in ids


async def test_empty_planner_output_still_yields_a_definition_of_done(tmp_path: Path):
    """Even a useless LLM response must not produce an empty contract."""
    codebase = _make_codebase(tmp_path / "toy")
    agent = PlannerAgent(_JsonLLM({}))

    result = await agent.execute(_state(codebase))

    assert result["total_sprints"] == 1
    assert result["sprint_contract"], "contract must never be empty"
    assert all(c["status"] == "FAIL" for c in result["sprint_contract"])


# ---------------------------------------------------------------------------
# Sensor summary shown to the Evaluator
# ---------------------------------------------------------------------------


def test_sensor_info_flags_collection_error():
    """0 passed / 0 failed with a non-0/1 exit code must not read as success."""
    info = _format_sensor_info({"tests": {"passed": 0, "failed": 0, "exit_code": 4}})

    assert "Exit code: 4" in info
    assert "WARNING" in info
    assert "FAIL" in info


def test_sensor_info_reports_counts_and_exit_code():
    """A normal run still reports counts, without the warning."""
    info = _format_sensor_info({"tests": {"passed": 25, "failed": 0, "exit_code": 0}})

    assert "Passed: 25, Failed: 0, Exit code: 0" in info
    assert "WARNING" not in info


def test_sensor_info_includes_lint_exit_code():
    """Lint's exit code is surfaced too — it is not always 0 when issue_count is 0."""
    info = _format_sensor_info({"lint": {"issue_count": 0, "exit_code": 2}})

    assert "Issues: 0, Exit code: 2" in info


def test_sensor_info_names_the_failing_tests():
    """'1 test failed' is not actionable — the Generator cannot fix what it cannot locate."""
    info = _format_sensor_info({
        "tests": {
            "passed": 20,
            "failed": 1,
            "exit_code": 1,
            "failed_tests": ["tests/test_tag_data_layer.py::test_tag_columns"],
        }
    })

    assert "Failing tests:" in info
    assert "tests/test_tag_data_layer.py::test_tag_columns" in info


def test_sensor_info_omits_the_failing_list_when_empty():
    info = _format_sensor_info({"tests": {"passed": 25, "failed": 0, "exit_code": 0}})

    assert "Failing tests:" not in info
