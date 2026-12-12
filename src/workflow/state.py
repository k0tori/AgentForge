from __future__ import annotations

from typing import Literal, TypedDict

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
