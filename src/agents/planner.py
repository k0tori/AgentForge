from __future__ import annotations

from src.agents.base import BaseAgent
from src.agents.prompts.planner import (
    PLANNER_SYSTEM_PROMPT,
    PLANNER_USER_PROMPT,
    REPLAN_SECTION,
)
from src.harness.context.disclosure import ProgressiveDisclosure
from src.tools.file_ops import read_file
from src.utils.json_extract import extract_json
from src.workflow.state import AgentState, Criterion, Step

# Criteria the harness guarantees regardless of what the LLM produced.
#
# Default-FAIL guarantees that every *listed* criterion starts as FAIL — it says
# nothing about whether the list is complete.  On 2026-10-04 the Planner produced
# ten purely structural criteria ("the file exists", "the class is declared") with
# no requirement that the code actually run.  The Evaluator marked all ten PASS
# and the harness merged a codebase that raised ImportError on startup
# (see docs/gap-closure-plan-2026-10-04.md, 缺陷 15).
#
# So the two most important questions are not left to the LLM's discretion.
# They are attached to the FINAL sprint — the completion gate — because an
# intermediate sprint may legitimately leave the project mid-flight.
MANDATORY_CRITERIA: list[dict] = [
    {
        "id": "mandatory-tests-pass",
        "description": (
            "The project's own test suite passes in the sprint workspace, as verified by the "
            "Evaluator's independent run_tests sensor (not by the Generator's own claim)"
        ),
        "status": "FAIL",
        "evidence": "",
        # 机械可查：整个测试套件必须绿。Evaluator 若在套件红的情况下判 PASS，
        # 证据链会把它打回 FAIL（批次 6.3）。
        "verification": {"type": "suite"},
    },
    {
        "id": "mandatory-app-runs",
        "description": (
            "The application imports and starts without errors — no ImportError, SyntaxError "
            "or test-collection error"
        ),
        "status": "FAIL",
        "evidence": "",
        # 收集失败（exit 4）就是 ImportError / SyntaxError 的可观测形式。
        "verification": {"type": "collects"},
    },
]


def _as_int(value: object) -> int | None:
    """Best-effort int conversion; returns None instead of raising."""
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _parse_criteria(raw: object, limit: int, sprint_id: int = 1) -> list[Criterion]:
    """Parse a criteria list defensively, forcing Default-FAIL on every entry.

    A malformed entry must not kill the whole plan — it is dropped instead.
    Default-FAIL is applied here rather than trusted from the LLM's output.

    ``sprint_id`` is stamped here rather than trusted from the model: the harness
    filters the active contract by ``sprint_id == current_sprint``, so a criterion
    that carries the wrong (or default) sprint would silently stop being judged.
    """
    if not isinstance(raw, list):
        return []
    out: list[Criterion] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        if not item.get("id") or not item.get("description"):
            continue
        check = item.get("verification")
        verification = None
        if isinstance(check, dict):
            if check.get("type") in ("suite", "collects", "inspection"):
                verification = {"type": check["type"]}
            elif check.get("type") == "tests" and isinstance(check.get("node_ids"), list):
                nodes = [n for n in check["node_ids"] if isinstance(n, str) and n.strip()]
                verification = {"type": "tests", "node_ids": nodes}
        try:
            out.append(Criterion(
                id=str(item["id"]),
                description=str(item["description"]),
                sprint_id=sprint_id,
                verification=verification,
            ))
        except ValueError:
            continue
    return out[:limit]


def _dedupe(criteria: list[Criterion]) -> list[Criterion]:
    """Drop criteria with ids that have already been seen, preserving order."""
    seen: set[str] = set()
    out: list[Criterion] = []
    for c in criteria:
        if c.id in seen:
            continue
        seen.add(c.id)
        out.append(c)
    return out


class PlannerAgent(BaseAgent):
    """Planner: analyzes codebase and produces plan + sprint contract."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.max_sprints = 5
        self.max_criteria = 10

    async def execute(self, state: AgentState) -> AgentState:
        """Analyze codebase and produce plan + sprint contract."""
        codebase_path = state.get("codebase_path", "./toy-repo")
        request = state.get("request", "")

        # Progressive disclosure: get codebase summary
        disclosure = ProgressiveDisclosure(codebase_path)
        codebase_summary = disclosure.summarize_codebase()

        # Read conventions
        conventions_path = f"{codebase_path}/CONVENTIONS.md"
        try:
            conventions = read_file(conventions_path, allowed_workspace=codebase_path)
        except FileNotFoundError:
            conventions = "No CONVENTIONS.md found."

        # Build prompt
        replan_reason = state.get("replan_reason")
        replan_section = REPLAN_SECTION.format(replan_reason=replan_reason) if replan_reason else ""
        system = PLANNER_SYSTEM_PROMPT.format(
            codebase_summary=self._truncate(codebase_summary),
            conventions=self._truncate(conventions),
            replan_section=replan_section,
        )
        user = PLANNER_USER_PROMPT.format(request=request)

        messages = self._build_messages(system, user)

        # Call LLM (regular chat, parse JSON manually for DeepSeek compatibility)
        response = await self.record_cost(messages, state, role="planner")
        content = response.content if isinstance(response.content, str) else str(response.content)

        # Extract JSON from response
        result = extract_json(content)
        plan = self._build_plan(result)

        return {
            **state,
            "plan": plan,
            "sprint_contract": [dict(c) for c in plan[0]["criteria"]],
            "current_sprint": 1,
            "total_sprints": len(plan),
            "error": None,
        }

    def _build_plan(self, result: dict) -> list[dict]:
        """Turn the Planner's JSON into a plan whose every Sprint owns its criteria.

        Also normalises Sprint ids to 1..N.  The Generator locates its work with
        ``step["id"] == current_sprint``, so non-sequential ids (1, 3, 5 …) would
        silently match nothing and the Sprint would run with a generic goal.
        """
        raw_steps = result.get("plan")
        raw_steps = raw_steps if isinstance(raw_steps, list) else []
        top_level = _parse_criteria(result.get("sprint_contract"), self.max_criteria)

        steps: list[Step] = []
        id_map: dict[int, int] = {}
        for raw in raw_steps[: self.max_sprints]:
            if not isinstance(raw, dict):
                continue
            new_id = len(steps) + 1
            old_id = _as_int(raw.get("id"))
            if old_id is not None:
                id_map[old_id] = new_id
            steps.append(Step(
                id=new_id,
                description=str(raw.get("description") or f"Sprint {new_id}"),
                dependencies=[d for d in (raw.get("dependencies") or []) if isinstance(d, int)],
                criteria=_parse_criteria(raw.get("criteria"), self.max_criteria, new_id),
            ))

        # Remap dependencies through the id normalisation so they stay meaningful.
        for step in steps:
            step.dependencies = [id_map.get(d, d) for d in step.dependencies]

        # Multi-sprint only works when EVERY sprint owns its criteria.  Otherwise
        # collapse to a single sprint: one coherent contract beats N sprints where
        # sprint 2..N have an empty contract — and an empty contract is unsatisfiable
        # by construction, so the run could never finish.
        if not steps or not all(step.criteria for step in steps):
            steps = [self._collapse_to_single_sprint(steps, top_level)]

        # The mandatory criteria are the completion gate, so they belong to the
        # FINAL sprint.  Putting them on every sprint would fail intermediate
        # sprints for leaving the project mid-flight, which is legitimate.
        final = steps[-1]
        # A model-supplied criterion must not override a reserved check by ID.
        reserved = {m["id"] for m in MANDATORY_CRITERIA}
        final.criteria = _dedupe([c for c in final.criteria if c.id not in reserved])
        final.criteria.extend(Criterion(**m, sprint_id=final.id) for m in MANDATORY_CRITERIA)

        return [step.model_dump() for step in steps]

    def _collapse_to_single_sprint(
        self,
        steps: list[Step],
        top_level: list[Criterion],
    ) -> Step:
        """Merge every sprint's criteria into one sprint when the split is unusable."""
        merged: list[Criterion] = []
        for step in steps:
            merged.extend(step.criteria)
        merged.extend(top_level)
        description = "; ".join(s.description for s in steps) or "Complete the request"
        # Everything now belongs to sprint 1, so re-stamp the ids: a criterion
        # still tagged with its old sprint would be filtered out of the active
        # contract and never judged.
        restamped = [
            c.model_copy(update={"sprint_id": 1}) for c in _dedupe(merged)
        ]
        return Step(
            id=1,
            description=description[:500],
            dependencies=[],
            criteria=restamped[: self.max_criteria],
        )
