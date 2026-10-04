from __future__ import annotations

from src.config import settings
from src.workflow.state import AgentState


def route_after_evaluate(state: AgentState) -> str:
    """Route after evaluation based on Contract-level binary status.

    This is the ONLY routing function in the StateGraph.
    It uses Contract-level FAIL/PASS, NOT Sprint-level weighted verdict.

    The single extra input is ``generator_stuck`` — a *mechanism* signal meaning
    "the last attempt produced zero file writes", i.e. retrying the same way is
    provably pointless.  It is deliberately NOT a score and NOT derived from the
    contract, so hard constraint 3 still holds: the PASS/FAIL decision itself is
    made purely by ``all(status == "PASS")`` below.

    Returns:
        "end" if ALL criteria PASS
        "replan" if the Generator stalled and replan budget remains
        "generate" if any FAIL and retries remaining
        "escalate" if any FAIL and max retries exceeded
    """
    contract = state.get("sprint_contract", [])
    retry_count = state.get("retry_count", 0)
    replan_count = state.get("replan_count", 0)

    # Check if ALL criteria are PASS
    all_pass = all(c.get("status") == "PASS" for c in contract)
    if all_pass:
        return "end"

    # A stalled Generator will not be fixed by another identical attempt.
    if state.get("generator_stuck") and replan_count < settings.MAX_REPLANS:
        return "replan"

    # Check retry budget (using config directly instead of instantiating LoopController)
    if retry_count < settings.MAX_SPRINT_RETRIES:
        return "generate"

    # Max retries exceeded
    return "escalate"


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
    unresolved = [
        c for c in contract if c.get("status") == "FAIL"
    ]

    error_msg = "Max sprint retries exceeded. Unresolved criteria:\n"
    for c in unresolved:
        error_msg += f"  - [{c.get('id')}] {c.get('description')}: {c.get('evidence', 'No evidence')}\n"

    return {
        **state,
        "error": error_msg,
        "final_verdict": "FAIL",
    }
