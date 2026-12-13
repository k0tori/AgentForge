from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, Field


class Criterion(BaseModel):
    """A single acceptance criterion in the sprint contract.

    Default status is FAIL — Generator must provide evidence to flip to PASS.

    ``verification`` says *how* the criterion is checked, and that is what turns
    the flip from an assertion into an evidence chain (批次 6.3).  The forms:

    ``{"type": "suite"}``
        The project's whole test suite runs green.
    ``{"type": "tests", "node_ids": ["tests/test_x.py::test_y"]}``
        Those specific tests pass.
    ``{"type": "collects"}``
        The suite can be collected at all — no ImportError / SyntaxError.
    ``{"type": "inspection"}`` or ``None``
        Only judgeable by reading the diff.  The weakest form; a PASS here rests
        entirely on the Evaluator's written ``evidence``.

    Only the mechanical forms can be checked against the sensors, and only they
    can contradict a status — see ``harness/evaluation/evidence.py``.
    """

    id: str
    description: str
    sprint_id: int = 1
    status: Literal["FAIL", "PASS"] = "FAIL"
    evidence: str = ""
    verification: dict | None = None


class Step(BaseModel):
    """A single Sprint in the execution plan.

    Each Sprint carries its **own** criteria.  A global contract spanning every
    Sprint cannot work: the Generator only ever executes one Sprint at a time, so
    criteria belonging to later Sprints are unsatisfiable and the run can never
    reach "all PASS" (缺陷 1).
    """

    id: int
    description: str
    dependencies: list[int] = Field(default_factory=list)
    criteria: list[Criterion] = Field(default_factory=list)


class ToolCall(BaseModel):
    """A recorded tool call in the execution trace."""

    tool_name: str
    args: dict
    result: str = ""
    timestamp: float = 0.0


class AgentState(TypedDict, total=False):
    """State that flows through the LangGraph StateGraph (section 4.1).

    Every node reads from and writes to this state.
    """

    request: str  # User's functional request
    plan: list[dict]  # Planner output: list of Steps, each carrying its own criteria
    sprint_contract: list[dict]  # Criteria of the CURRENT sprint only, all start FAIL
    execution_trace: list[dict]  # Generator's tool calls (only Generator sees this)
    code_diff: str  # Generator's final code output
    eval_feedback: str | None  # Evaluator's specific feedback for retries
    retry_count: int  # Retries used on the CURRENT sprint
    task_id: str  # Task UUID for tracking
    codebase_path: str  # Path to the target codebase
    sprint_workspace: str  # 本轮 Sprint 的隔离工作目录路径
    current_sprint: int  # Current sprint number (advances on each sprint PASS)
    total_sprints: int  # Number of sprints in the plan (set by the Planner)
    preserve_workspace: bool  # Keep the workspace when advancing to the next sprint
    result_branch: str  # Git branch that received a passing run
    final_verdict: str | None  # Sprint-level verdict (report only, not routing)
    sensors_passed: bool  # pytest and ruff both exited 0; required to end the loop
    sensor_target: str  # Path sensors actually tested (auditable evidence)
    dimension_scores: dict  # Evaluator's per-dimension scores (feeds the report, not routing)
    blocking_issues: list  # Evaluator's blocking issues (persisted to evaluations)
    evidence_issues: list  # Broken links in the criterion↔measurement chain (批次 6.3)
    failure_attribution: dict  # Where the failing tests came from (缺陷 18)
    calibration_report: dict | None  # Judge-drift report when calibration is enabled (report only, not routing)
    retrieval_contexts: list  # Retrieved contents for persistence-side metrics (Evaluator must never see)
    loop_stop_reason: str  # Why the Generator's tool loop ended (diagnostic, not routing)
    writes_completed: int  # Successful write_file calls in the last attempt
    generator_stuck: bool  # True when the last attempt produced 0 file writes
    replan_count: int  # How many times the task was sent back to the Planner
    replan_reason: str | None  # Why the Planner was asked to re-plan
    codebase_rolled_back: bool  # Whether replan succeeded in restoring the task origin
    error: str | None  # Safe error message if the task failed
    error_code: str | None  # Stable failure code, safe to store and stream
    degradations: list  # Optional subsystems that were skipped, such as retrieval
    cost_tracker: object  # CostTracker instance (typed as object to avoid circular import)
    cost_breakdown: dict  # Serialized per-role cost breakdown for API response
    trace_collector: object  # Live TraceCollector for the current run (section 6.1)
    structured_trace: dict  # Finalized TraceCollector.to_dict() — what gets persisted
    trace: dict  # Serialized execution trace returned to API clients
    ablation_profile: object  # AblationProfile for this run (None/unset = full harness)


# ---------------------------------------------------------------------------
# Runtime validation
#
# AgentState stays a TypedDict because LangGraph merges node outputs through
# TypedDict channels — a Pydantic model cannot take that role. What TypedDict
# cannot give is runtime checking, so validate_agent_state fills that gap:
# nodes may return partial updates and tests build partial states, hence
# absent keys are left alone and only present fields (plus the cross-field
# invariants that need two present fields) are checked.
# ---------------------------------------------------------------------------

_STR_FIELDS = (
    "request", "task_id", "codebase_path", "sprint_workspace", "code_diff",
    "sensor_target", "loop_stop_reason", "result_branch", "final_verdict",
)
_STR_OR_NONE_FIELDS = ("eval_feedback", "error", "error_code", "replan_reason")
_INT_FIELDS = ("current_sprint", "total_sprints", "retry_count", "replan_count", "writes_completed")
_BOOL_FIELDS = ("preserve_workspace", "sensors_passed", "generator_stuck", "codebase_rolled_back")
_LIST_FIELDS = (
    "plan", "sprint_contract", "execution_trace", "degradations",
    "retrieval_contexts", "blocking_issues", "evidence_issues",
)
_DICT_FIELDS = ("dimension_scores", "failure_attribution", "calibration_report", "cost_breakdown", "structured_trace")


def _check_criterion(item: object, where: str, errors: list[str]) -> None:
    if not isinstance(item, Mapping):
        errors.append(f"{where}: criterion must be a mapping, got {type(item).__name__}")
        return
    status = item.get("status")
    if status is not None and status not in ("PASS", "FAIL"):
        errors.append(f"{where}: status must be PASS or FAIL, got {status!r}")
    sprint_id = item.get("sprint_id")
    if sprint_id is not None and (not isinstance(sprint_id, int) or isinstance(sprint_id, bool) or sprint_id < 1):
        errors.append(f"{where}: sprint_id must be an int >= 1, got {sprint_id!r}")
    for field in ("id", "description"):
        value = item.get(field)
        if value is not None and not isinstance(value, str):
            errors.append(f"{where}: {field} must be a string, got {type(value).__name__}")


def validate_agent_state(state: Mapping[str, Any]) -> list[str]:
    """Return invariant violations in ``state`` (empty list means valid).

    Checks the invariants the rest of the harness silently relies on:
    Default-FAIL contract statuses stay binary, sprint pointers are
    coherent (``1 <= current_sprint <= total_sprints``), retry/replan
    counters are non-negative, and fields carry the types their readers
    assume. Deliberately permissive about absent keys and unknown keys:
    ``AgentState`` is ``total=False`` and nodes return partial updates.
    """
    errors: list[str] = []
    if not isinstance(state, Mapping):
        return [f"state must be a mapping, got {type(state).__name__}"]
    for field in _STR_FIELDS:
        if field in state and state[field] is not None and not isinstance(state[field], str):
            errors.append(f"{field}: must be a string, got {type(state[field]).__name__}")
    for field in _STR_OR_NONE_FIELDS:
        if field in state and state[field] is not None and not isinstance(state[field], str):
            errors.append(f"{field}: must be a string or None, got {type(state[field]).__name__}")
    for field in _INT_FIELDS:
        if field in state:
            value = state[field]
            if not isinstance(value, int) or isinstance(value, bool):
                errors.append(f"{field}: must be an int, got {type(value).__name__}")
    for field in _BOOL_FIELDS:
        if field in state and not isinstance(state[field], bool):
            errors.append(f"{field}: must be a bool, got {type(state[field]).__name__}")
    for field in _LIST_FIELDS:
        if field in state and state[field] is not None and not isinstance(state[field], list):
            errors.append(f"{field}: must be a list, got {type(state[field]).__name__}")
    for field in _DICT_FIELDS:
        if field in state and state[field] is not None and not isinstance(state[field], dict):
            errors.append(f"{field}: must be a dict, got {type(state[field]).__name__}")

    current = state.get("current_sprint")
    total = state.get("total_sprints")
    if isinstance(current, int) and not isinstance(current, bool) and current < 1:
        errors.append(f"current_sprint: must be >= 1, got {current}")
    if isinstance(total, int) and not isinstance(total, bool) and total < 1:
        errors.append(f"total_sprints: must be >= 1, got {total}")
    if (
        isinstance(current, int) and not isinstance(current, bool)
        and isinstance(total, int) and not isinstance(total, bool)
        and current > total
    ):
        errors.append(f"current_sprint ({current}) must not exceed total_sprints ({total})")
    for field in ("retry_count", "replan_count", "writes_completed"):
        value = state.get(field)
        if isinstance(value, int) and not isinstance(value, bool) and value < 0:
            errors.append(f"{field}: must be >= 0, got {value}")

    contract = state.get("sprint_contract")
    if isinstance(contract, list):
        for index, item in enumerate(contract):
            _check_criterion(item, f"sprint_contract[{index}]", errors)
    plan = state.get("plan")
    if isinstance(plan, list):
        for index, step in enumerate(plan):
            if not isinstance(step, Mapping):
                errors.append(f"plan[{index}]: step must be a mapping, got {type(step).__name__}")
                continue
            step_id = step.get("id")
            if step_id is not None and (not isinstance(step_id, int) or isinstance(step_id, bool) or step_id < 1):
                errors.append(f"plan[{index}]: id must be an int >= 1, got {step_id!r}")
            criteria = step.get("criteria")
            if criteria is not None:
                if not isinstance(criteria, list):
                    errors.append(f"plan[{index}].criteria: must be a list")
                else:
                    for c_index, item in enumerate(criteria):
                        _check_criterion(item, f"plan[{index}].criteria[{c_index}]", errors)
    return errors


def validate_or_raise(state: Mapping[str, Any]) -> None:
    """Raise ``ValueError`` listing every invariant violation, if any."""
    errors = validate_agent_state(state)
    if errors:
        raise ValueError("Invalid AgentState: " + "; ".join(errors))
