from __future__ import annotations

from src.config import settings
from src.workflow.state import AgentState


def route_after_evaluate(state: AgentState) -> str:
    """Route after evaluation based on Contract-level binary status.

    This is the ONLY routing function in the StateGraph.
    It uses Contract-level FAIL/PASS, NOT Sprint-level weighted verdict.

    ``sprint_contract`` holds the CURRENT sprint's criteria only (缺陷 1: a global
    contract spanning every sprint can never reach "all PASS", because the
    Generator executes one sprint at a time).

    Two extra inputs are deliberately NOT scores:
    - ``generator_stuck``: a mechanism signal meaning "the last attempt produced
      zero file writes", so retrying identically is provably pointless.
    - sprint position: purely structural (is there a later sprint?).

    The PASS/FAIL decision itself is still ``all(status == "PASS")``.

    Returns:
        "end" if ALL of the current sprint's criteria PASS and it was the last sprint
        "next_sprint" if all PASS and more sprints remain
        "replan" if the Generator stalled and replan budget remains
        "generate" if any FAIL and retries remaining
        "escalate" if any FAIL and max retries exceeded
    """
    contract = state.get("sprint_contract", [])
    retry_count = state.get("retry_count", 0)
    replan_count = state.get("replan_count", 0)
    current_sprint = state.get("current_sprint", 1)
    total_sprints = state.get("total_sprints", 1)

    # An empty contract means the Planner produced no definition of done.
    # `all([])` is True, which would otherwise route straight to "end" and merge
    # whatever the Generator happened to write.
    if not contract:
        return "escalate"

    # Check if ALL criteria are PASS
    all_pass = all(c.get("status") == "PASS" for c in contract)
    if all_pass:
        return "end" if current_sprint >= total_sprints else "next_sprint"

    # A stalled Generator will not be fixed by another identical attempt.
    if state.get("generator_stuck") and replan_count < settings.MAX_REPLANS:
        return "replan"

    # Check retry budget (using config directly instead of instantiating LoopController)
    if retry_count < settings.MAX_SPRINT_RETRIES:
        return "generate"

    # Max retries exceeded
    return "escalate"


def handle_next_sprint(state: AgentState) -> AgentState:
    """Advance to the next sprint after the current one passed.

    The workspace was already merged by ``_route_and_cleanup``, so the next
    sprint seeds from a codebase that now contains the previous sprint's work.
    Loading the next sprint's own criteria here is what keeps the contract and
    the execution in sync.
    """
    current = state.get("current_sprint", 1)
    next_sprint = current + 1

    criteria: list[dict] = []
    for step in state.get("plan", []):
        if step.get("id") == next_sprint:
            criteria = step.get("criteria", [])
            break

    return {
        **state,
        "current_sprint": next_sprint,
        "sprint_contract": [dict(c) for c in criteria],
        "retry_count": 0,
        "generator_stuck": False,
        "loop_stop_reason": "",
        "writes_completed": 0,
        "eval_feedback": None,
        "sprint_workspace": "",
        "code_diff": "",
    }


def handle_replan(state: AgentState) -> AgentState:
    """Bookkeeping for a replan: send the task back to the Planner.

    The sprint workspace is discarded by ``_route_and_cleanup`` (a replan means
    the approach was wrong, so the partial code is not worth keeping).  Here we
    reset the retry budget so the new plan gets a real chance, and hand the
    stalled reason to the Planner so it changes approach instead of repeating it.
    """
    stop_reason = state.get("loop_stop_reason") or "unknown"
    writes = state.get("writes_completed", 0)

    return {
        **state,
        "retry_count": 0,
        "replan_count": state.get("replan_count", 0) + 1,
        "replan_reason": (
            f"The previous attempt completed {writes} file writes and its tool loop "
            f"stopped because of: {stop_reason}. The Generator could not make progress "
            "on that plan."
        ),
        "generator_stuck": False,
        "loop_stop_reason": "",
        "eval_feedback": None,
        "sprint_workspace": "",
        "code_diff": "",
    }


def handle_escalation(state: AgentState) -> AgentState:
    """Handle escalation when max retries are exceeded.

    Produces a structured failure report with specific unresolved items.
    """
    contract = state.get("sprint_contract", [])
    current_sprint = state.get("current_sprint", 1)
    total_sprints = state.get("total_sprints", 1)

    if not contract:
        error_msg = (
            f"Sprint {current_sprint}/{total_sprints} has an empty contract — "
            "the Planner produced no acceptance criteria for it, so there is no "
            "definition of done to work against."
        )
    else:
        unresolved = [c for c in contract if c.get("status") == "FAIL"]
        error_msg = (
            f"Sprint {current_sprint}/{total_sprints}: max retries exceeded. "
            "Unresolved criteria:\n"
        )
        for c in unresolved:
            error_msg += f"  - [{c.get('id')}] {c.get('description')}: {c.get('evidence', 'No evidence')}\n"

    return {
        **state,
        "error": error_msg,
        "final_verdict": "FAIL",
    }
