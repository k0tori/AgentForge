from __future__ import annotations

import json
import logging

from src.agents.base import BaseAgent
from src.agents.prompts.evaluator import EVALUATOR_SYSTEM_PROMPT, EVALUATOR_USER_PROMPT
from src.config import settings
from src.harness.evaluation.calibration import CalibrationSuite
from src.harness.evaluation.evidence import (
    CONTRADICTION,
    EvidenceIssue,
    enforce_evidence_chain,
    suite_green,
)
from src.harness.evaluation.fresh_context import (
    FreshContextEvaluator,
    build_state_digest,
    truncate_diff,
)
from src.harness.evaluation.provenance import attribute_failures, format_for_generator
from src.harness.evaluation.rubric import compute_verdict, weighted_score
from src.harness.sandbox.commands import run_sensor
from src.harness.sandbox.session import sandbox_session
from src.tools.file_ops import read_file
from src.tools.test_ops import run_lint, run_tests
from src.utils.json_extract import extract_json
from src.workflow.sprints import active_criteria
from src.workflow.state import AgentState, Criterion

logger = logging.getLogger(__name__)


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


def assess_sensors(sensor_results: dict) -> tuple[bool, str]:
    """Return whether pytest and ruff both ran cleanly, plus a short explanation."""
    if sensor_results.get("error") and "tests" not in sensor_results:
        return False, f"Sensors failed to run: {sensor_results['error']}"

    notes: list[str] = []
    ok = True

    tests = sensor_results.get("tests")
    if not isinstance(tests, dict):
        ok = False
        notes.append("Tests did not run.")
    else:
        exit_code = tests.get("exit_code", 1)
        failed = tests.get("failed")
        if not suite_green(sensor_results):
            ok = False
            notes.append(
                f"Tests did not confirm a pass (exit={exit_code}, passed={tests.get('passed', 0)}, failed={failed})."
            )
            output = tests.get("output") or ""
            if output:
                notes.append(str(output)[-1500:])

    lint = sensor_results.get("lint")
    if not isinstance(lint, dict):
        ok = False
        notes.append("Lint did not run.")
    elif lint.get("exit_code", 1) != 0:
        ok = False
        notes.append(f"Lint failed (exit={lint.get('exit_code')}, issues={lint.get('issue_count', 0)}).")

    return ok, "\n".join(notes)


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
        active = active_criteria(state)
        active_ids = {c.get("id") for c in active}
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
        eval_input = self.fresh_context.build_eval_input(code_diff, active)
        if not self.fresh_context.validate_no_leakage(eval_input, state):
            raise RuntimeError("Evaluator input includes the generator execution trace")

        # Read conventions
        conventions_path = f"{codebase_path}/CONVENTIONS.md"
        try:
            conventions = read_file(conventions_path, allowed_workspace=codebase_path)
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
        #
        # The ablation's "no sensors" arm skips this entirely (批次 6.1).  The
        # Evaluator then judges from the diff alone, which is the point: those
        # two arms differ only in whether the harness *measured* anything.
        profile = state.get("ablation_profile")
        sensor_results: dict = {}
        if profile is not None and not profile.sensors:
            user += (
                "\n\n=== COMPUTATIONAL SENSORS ===\n"
                "DISABLED in this configuration — no independent test or lint run "
                "was performed. Judge only from the diff and the current files."
            )
            # Nothing was measured, so nothing can gate on it.  Leaving this False
            # would make an unmeasured arm fail the sensor gate by construction.
            sensors_passed, sensor_detail = True, ""
        else:
            task_id = str(state.get("task_id") or "task")
            with sandbox_session(sprint_workspace, task_id=task_id, role="evaluate"):
                sensor_results = await self._run_sensors(sprint_workspace)
            sensors_passed, sensor_detail = assess_sensors(sensor_results)
            user += _format_sensor_info(sensor_results)
            if not sensors_passed and sensor_detail:
                user += f"\n\n## Sensor Gate\n{sensor_detail}"
        messages = self._build_messages(system, user)

        # Call LLM for reasoning sensors (regular chat + JSON parsing)
        response = await self.record_cost(messages, state, role="evaluator")
        content = response.content if isinstance(response.content, str) else str(response.content)
        result = extract_json(content)

        # Update contract statuses
        updated_contract = []
        for criterion in contract:
            if criterion.get("id") not in active_ids:
                updated_contract.append(criterion)
                continue
            # A retry may change earlier passing work. Missing judgements
            # must not inherit a previous PASS or its evidence.
            c = Criterion(**{**criterion, "status": "FAIL", "evidence": ""})
            for eval_criterion in result.get("criteria_results", []):
                if eval_criterion.get("id") == c.id:
                    raw_status = eval_criterion.get("status", "FAIL")
                    c.status = raw_status if raw_status in ("PASS", "FAIL") else "FAIL"
                    c.evidence = eval_criterion.get("evidence", "")
                    break
            updated_contract.append(c.model_dump())

        # Evidence chain (批次 6.3): a criterion that declares a mechanical check
        # is verified against the sensor output, and a PASS the measurement
        # contradicts is demoted back to FAIL.  This is the guard against the
        # 缺陷 15 shape — criteria satisfied on paper while the code does not run.
        evidence_issues: list[EvidenceIssue] = []
        if sensor_results:
            updated_contract, evidence_issues = enforce_evidence_chain(updated_contract, sensor_results)
            for issue in evidence_issues:
                if issue.kind == CONTRADICTION:
                    logger.warning("Evidence chain contradiction: %s — %s", issue.criterion_id, issue.detail)

        # Attribute the failing tests to this sprint's own work (缺陷 18).
        # Two consecutive real runs died on assertions the Generator had just
        # written, and nothing told it so — it kept "fixing" a correct
        # implementation.  This is a fact from the diff manifest crossed with the
        # sensor's failing node ids, not a judgement.
        failure_attribution = attribute_failures(
            eval_input.code_diff,
            (sensor_results.get("tests") or {}).get("failed_tests") or [],
        )

        # Build eval feedback for Generator (only if FAIL)
        blocking = result.get("blocking_issues", [])
        feedback = result.get("feedback", "")
        eval_feedback = None
        has_fail = any(
            c["status"] == "FAIL" for c in updated_contract if c.get("id") in active_ids
        ) or not sensors_passed
        if has_fail:
            passed = [c for c in updated_contract if c["status"] == "PASS"]
            parts = []
            attribution_section = format_for_generator(failure_attribution)
            if attribution_section:
                # First, because it changes what the rest of the feedback means:
                # "the suite is red" reads very differently when the red tests are
                # the ones the Generator wrote ten seconds ago.
                parts.append(attribution_section)
            if passed:
                parts.append("Already passing (DO NOT break these):\n" + json.dumps(passed, indent=2))
            parts.append("Issues found:\n" + json.dumps(blocking, indent=2))
            parts.append("Feedback:\n" + feedback)
            if not sensors_passed:
                parts.append("Computational sensors failed:\n" + sensor_detail)
            eval_feedback = "\n\n".join(parts)

        # Compute sprint-level verdict (for report only, not routing)
        dimension_scores = result.get("dimension_scores", {})
        sprint_verdict = compute_verdict(dimension_scores)

        # LLM-as-judge calibration (section 5.6): opt-in via
        # CALIBRATION_SAMPLES_PATH, because every sample costs an extra
        # evaluator LLM call. Report-only like the verdict above — a drifting
        # judge is surfaced in state, never silently routed on. A broken
        # samples file must not fail a task that already evaluated fine, so
        # failures are recorded in the report instead of raised.
        calibration_report: dict | None = None
        if settings.CALIBRATION_SAMPLES_PATH:
            try:
                calibration_report = await self.run_calibration_check(state)
                if calibration_report.get("needs_recalibration"):
                    logger.warning(
                        "Evaluator calibration drift %.1f exceeds threshold %.1f "
                        "(%s samples)",
                        calibration_report.get("average_drift", 0.0),
                        calibration_report.get("drift_threshold", 0.0),
                        calibration_report.get("n_samples", 0),
                    )
            except Exception as exc:
                logger.warning("Calibration check failed, evaluation unaffected: %s", exc)
                calibration_report = {"error": str(exc)}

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
            # Broken links in the evidence chain, for the report.  Contradictions
            # have already been applied to the contract above; `unsupported`
            # findings are recorded here rather than silently dropped.
            "evidence_issues": [issue.as_dict() for issue in evidence_issues],
            # Where the failing tests came from — for the report, and for the
            # Generator via eval_feedback.
            "failure_attribution": failure_attribution.as_dict(),
            "calibration_report": calibration_report,
            "sensors_passed": sensors_passed,
            "error": None,
        }

    async def score_diff(
        self,
        code_diff: str,
        contract: list[dict],
        state: AgentState | None = None,
    ) -> dict:
        """Score one recorded diff against a contract (reasoning sensor only).

        This is the calibration adapter: the same fresh-context prompt the
        real evaluation uses (`build_eval_input` trims to diff + contract,
        so no execution trace can leak in), but with NO computational
        sensors — calibration samples are recorded diffs with no workspace
        to test in. That limitation is stated in the prompt rather than
        letting the model assume tests ran.

        Returns the weighted rubric score on the 0-100 scale the human
        ratings use: ``{"score": float, "dimension_scores": {...}}``.
        """
        eval_input = self.fresh_context.build_eval_input(code_diff, contract)
        system = EVALUATOR_SYSTEM_PROMPT.format(
            conventions="No project conventions are provided for calibration scoring."
        )
        user = EVALUATOR_USER_PROMPT.format(
            sprint_info=(
                "Calibration scoring: no computational sensors were run for "
                "calibration samples. Judge only from the diff against the "
                "contract below, and still return dimension_scores."
            ),
            code_diff=truncate_diff(eval_input.code_diff, self.MAX_DIFF_CHARS),
            current_state="",
            sprint_contract=json.dumps(eval_input.sprint_contract, indent=2),
        )
        messages = self._build_messages(system, user)
        response = await self.record_cost(messages, state or {}, role="evaluator")
        content = response.content if isinstance(response.content, str) else str(response.content)
        result = extract_json(content)
        dimension_scores = result.get("dimension_scores", {}) if isinstance(result, dict) else {}
        if not isinstance(dimension_scores, dict):
            dimension_scores = {}
        return {
            "score": weighted_score(dimension_scores),
            "dimension_scores": dimension_scores,
            "criteria_results": result.get("criteria_results", []) if isinstance(result, dict) else [],
        }

    def make_calibration_evaluator_fn(self, state: AgentState | None = None):
        """Adapt this agent to the `CalibrationSuite` evaluator_fn shape."""

        async def _evaluator_fn(code_diff: str, contract: list[dict]) -> dict:
            return await self.score_diff(code_diff, contract, state)

        return _evaluator_fn

    async def run_calibration_check(
        self,
        state: AgentState | None = None,
        samples_path: str | None = None,
    ) -> dict:
        """Load calibration samples and measure this judge's drift on them.

        `samples_path` defaults to `settings.CALIBRATION_SAMPLES_PATH`.
        Raises FileNotFoundError/ValueError for a missing or malformed file;
        the `execute()` hook converts that into a report error.
        """
        path = samples_path if samples_path is not None else settings.CALIBRATION_SAMPLES_PATH
        suite = CalibrationSuite.from_jsonl(
            path, drift_threshold=settings.CALIBRATION_DRIFT_THRESHOLD
        )
        return await suite.run_calibration(self.make_calibration_evaluator_fn(state))

    async def _run_sensors(self, sprint_workspace: str) -> dict:
        """Run computational sensors (tests + lint) independently.

        Args:
            sprint_workspace: Path to the sprint workspace directory where
                Generator wrote its code. This is the directory being tested.
        """
        results = {}
        try:
            results["tests"] = await run_sensor(run_tests, sprint_workspace, allowed_workspace=sprint_workspace)
            results["lint"] = await run_sensor(run_lint, sprint_workspace, allowed_workspace=sprint_workspace)
        except Exception as e:
            results["error"] = str(e)
        return results
