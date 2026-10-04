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
MANDATORY_CRITERIA: list[dict] = [
    {
        "id": "mandatory-tests-pass",
        "description": (
            "The project's own test suite passes in the sprint workspace, as verified by the "
            "Evaluator's independent run_tests sensor (not by the Generator's own claim)"
        ),
        "status": "FAIL",
        "evidence": "",
    },
    {
        "id": "mandatory-app-runs",
        "description": (
            "The application imports and starts without errors — no ImportError, SyntaxError "
            "or test-collection error"
        ),
        "status": "FAIL",
        "evidence": "",
    },
]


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
            conventions = read_file(conventions_path)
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

        # Parse and validate
        plan = [Step(**s).model_dump() for s in result.get("plan", [])][:self.max_sprints]
        contract = [Criterion(**c).model_dump() for c in result.get("sprint_contract", [])][:self.max_criteria]

        # Ensure all criteria start as FAIL
        for c in contract:
            c["status"] = "FAIL"
            c["evidence"] = ""

        # Append the non-negotiable criteria.  The cap above applies to the LLM's
        # own list; these are added on top because dropping them would defeat the
        # point of having them.
        existing_ids = {c["id"] for c in contract}
        for mandatory in MANDATORY_CRITERIA:
            if mandatory["id"] not in existing_ids:
                contract.append(dict(mandatory))

        return {
            **state,
            "plan": plan,
            "sprint_contract": contract,
            "current_sprint": 1,
        }
