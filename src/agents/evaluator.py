from __future__ import annotations

import json

from src.agents.base import BaseAgent
from src.agents.prompts.evaluator import EVALUATOR_SYSTEM_PROMPT, EVALUATOR_USER_PROMPT
from src.harness.evaluation.fresh_context import (
    FreshContextEvaluator,
    build_state_digest,
    truncate_diff,
)
from src.harness.evaluation.rubric import compute_verdict
from src.tools.file_ops import read_file
from src.tools.test_ops import run_lint, run_tests
from src.utils.json_extract import extract_json
from src.workflow.state import AgentState, Criterion


def _format_sensor_info(sensor_results: dict) -> str:
    """Render computational sensor output for the Evaluator's prompt.

    The exit code matters as much as the counts.  pytest exits 0 (all passed),
    1 (some failed), 2 (interrupted), 3 (internal error), 4 (usage error) or
    5 (no tests collected).  A broken import produces ``passed: 0, failed: 0``
    with exit code 4 — which reads like "nothing failed" unless it is spelled
    out.  That is exactly how a codebase that could not even be imported got
    marked as passing on 2026-10-04 (see 缺陷 15).
    """
    info = ""
    if "tests" in sensor_results:
        test_res = sensor_results["tests"]
        passed = test_res.get("passed", 0)
        failed = test_res.get("failed", 0)
        exit_code = test_res.get("exit_code")
        info += (
            f"\n\n## Independent Test Results\n"
            f"Passed: {passed}, Failed: {failed}, Exit code: {exit_code}"
        )
        failed_tests = test_res.get("failed_tests") or []
        if failed_tests:
            # Name them.  "1 test failed" is not actionable: the Generator cannot
            # fix what it cannot locate, and the Evaluator is left guessing.
            info += "\nFailing tests:\n" + "\n".join(f"  - {t}" for t in failed_tests)
        if exit_code not in (0, 1):
            info += (
                "\nWARNING: the test run did not complete (exit code above is neither 0 "
                "nor 1), which usually means a collection error — the code under test "
                "cannot even be imported. Do NOT read '0 failed' as success: treat every "
                "criterion about tests or runnability as FAIL."
            )
    if "lint" in sensor_results:
        lint_res = sensor_results["lint"]
        info += (
            f"\n\n## Independent Lint Results\n"
            f"Issues: {lint_res.get('issue_count', 0)}, Exit code: {lint_res.get('exit_code')}"
        )
    return info


class EvaluatorAgent(BaseAgent):
    """Evaluator: independently evaluates code against the sprint contract.

    CRITICAL: This agent sees ONLY code_diff + sprint_contract.
    It NEVER sees execution_trace or Generator's intermediate attempts.
    """

    # Budget for the diff body.  Larger than the generic 8000-char truncation
    # because a real multi-file sprint diff runs to ~12k, and cutting it off is
    # what made the Evaluator report existing files as absent (缺陷 12).
    # Anything beyond this is elided per file, with an explicit marker.
    MAX_DIFF_CHARS: int = 24_000

    # Budget for the current-state digest.  Earlier sprints merge as checkpoints,
    # so a criterion about a file written in an earlier sprint has no diff at all
    # — the Evaluator needs the artifact itself, not just the delta (缺陷 16).
    MAX_STATE_CHARS: int = 24_000

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fresh_context = FreshContextEvaluator()

    async def execute(self, state: AgentState) -> AgentState:
        """Evaluate code against sprint contract with fresh context isolation."""
        code_diff = state.get("code_diff", "")
        contract = state.get("sprint_contract", [])
        codebase_path = state.get("codebase_path", "./toy-repo")

        # The Evaluator tests (and now also inspects) the sprint workspace, never
        # the original codebase.  Resolved before the prompt is built because the
        # current-state digest is part of that prompt.
        sprint_workspace = state.get("sprint_workspace", "")
        if not sprint_workspace:
            raise ValueError(
                "sprint_workspace is not set in state — Generator must run before Evaluator. "
                "Falling back to codebase_path would test the original code, not the Generator's output."
            )

        # CRITICAL: Build isolated input — only code_diff + sprint_contract
        eval_input = self.fresh_context.build_eval_input(code_diff, contract)

        # Read conventions
        conventions_path = f"{codebase_path}/CONVENTIONS.md"
        try:
            conventions = read_file(conventions_path)
        except FileNotFoundError:
            conventions = "No conventions found."

        # Build prompt with ONLY the isolated input
        contract_text = json.dumps(eval_input.sprint_contract, indent=2)
        current_sprint = state.get("current_sprint", 1)
        total_sprints = state.get("total_sprints", 1)
        sprint_info = (
            f"This is sprint {current_sprint} of {total_sprints}. The Generator was only "
            "asked to complete THIS sprint. Evaluate only the criteria listed below — work "
            "belonging to later sprints is not expected yet, so do not fail a criterion "
            "because of something a later sprint will add."
        )
        system = EVALUATOR_SYSTEM_PROMPT.format(conventions=self._truncate(conventions))
        user = EVALUATOR_USER_PROMPT.format(
            sprint_info=sprint_info,
            code_diff=truncate_diff(eval_input.code_diff, self.MAX_DIFF_CHARS),
            current_state=build_state_digest(sprint_workspace, self.MAX_STATE_CHARS),
            sprint_contract=contract_text,
        )

        # Run computational sensors independently — test the sprint workspace,
        # not the original codebase, so results reflect Generator's actual changes.
        sensor_results = await self._run_sensors(sprint_workspace)

        # Append sensor results to user message
        sensor_info = _format_sensor_info(sensor_results)

        user += sensor_info
        messages = self._build_messages(system, user)

        # Call LLM for reasoning sensors (regular chat + JSON parsing)
        response = await self.record_cost(messages, state, role="evaluator")
        content = response.content if isinstance(response.content, str) else str(response.content)
        result = extract_json(content)

        # Update contract statuses
        updated_contract = []
        for criterion in contract:
            c = Criterion(**criterion)
            for eval_criterion in result.get("criteria_results", []):
                if eval_criterion.get("id") == c.id:
                    c.status = eval_criterion.get("status", "FAIL")
                    c.evidence = eval_criterion.get("evidence", "")
                    break
            updated_contract.append(c.model_dump())

        # Build eval feedback for Generator (only if FAIL)
        blocking = result.get("blocking_issues", [])
        feedback = result.get("feedback", "")
        eval_feedback = None
        has_fail = any(c["status"] == "FAIL" for c in updated_contract)
        if has_fail:
            passed = [c for c in updated_contract if c["status"] == "PASS"]
            parts = []
            if passed:
                parts.append("Already passing (DO NOT break these):\n" + json.dumps(passed, indent=2))
            parts.append("Issues found:\n" + json.dumps(blocking, indent=2))
            parts.append("Feedback:\n" + feedback)
            eval_feedback = "\n\n".join(parts)

        # Compute sprint-level verdict (for report only, not routing)
        dimension_scores = result.get("dimension_scores", {})
        sprint_verdict = compute_verdict(dimension_scores)

        # Increment retry_count if any criteria failed
        retry_count = state.get("retry_count", 0)
        if has_fail:
            retry_count += 1

        return {
            **state,
            "sprint_contract": updated_contract,
            "eval_feedback": eval_feedback,
            "final_verdict": sprint_verdict,
            "retry_count": retry_count,
            "sensor_target": sprint_workspace,
            # Surfaced so the persistence layer can fill
            # ``evaluations.dimensions`` / ``evaluations.blocking_issues``.
            # Report-only, exactly like ``final_verdict``: neither feeds routing.
            "dimension_scores": dimension_scores,
            "blocking_issues": blocking,
        }

    async def _run_sensors(self, sprint_workspace: str) -> dict:
        """Run computational sensors (tests + lint) independently.

        Args:
            sprint_workspace: Path to the sprint workspace directory where
                Generator wrote its code. This is the directory being tested.
        """
        results = {}
        try:
            results["tests"] = run_tests(sprint_workspace, allowed_workspace=sprint_workspace)
            results["lint"] = run_lint(sprint_workspace, allowed_workspace=sprint_workspace)
        except Exception as e:
            results["error"] = str(e)
        return results
