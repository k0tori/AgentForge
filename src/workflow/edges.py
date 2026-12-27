from __future__ import annotations

from src.config import settings
from src.harness.workspace import SprintWorkspace
from src.workflow.sprints import active_criteria, next_sprint_id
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
        "end" if ALL of the current sprint's criteria PASS, the sensors passed
            and no later sprint remains
        "next_sprint" if all PASS, sensors passed and more sprints remain
        "replan" if the Generator stalled and replan budget remains
        "generate" if any FAIL and retries remaining
        "escalate" if any FAIL and max retries exceeded
    """
    if state.get("error"):
        return "escalate"

    contract = active_criteria(state)
    retry_count = state.get("retry_count", 0)
    replan_count = state.get("replan_count", 0)
    current_sprint = state.get("current_sprint", 1)
    total_sprints = state.get("total_sprints", 1)

    # An empty contract means the Planner produced no definition of done.
    # `all([])` is True, which would otherwise route straight to "end" and merge
    # whatever the Generator happened to write.
    if not contract:
        return "escalate"

    all_pass = all(c.get("status") == "PASS" for c in contract)
    sensors_passed = state.get("sensors_passed", True)

    if all_pass and sensors_passed:
        # Two ways a later sprint can exist: the contract itself still carries
        # criteria tagged with a higher sprint_id, or the plan has more steps
        # than the pointer has reached.
        if next_sprint_id(state) is not None or current_sprint < total_sprints:
            return "next_sprint"
        return "end"

    # A stalled Generator will not be fixed by another identical attempt.
    if state.get("generator_stuck") and replan_count < settings.MAX_REPLANS:
        return "replan"

    if retry_count < settings.MAX_SPRINT_RETRIES:
        return "generate"

    return "escalate"


def handle_next_sprint(state: AgentState) -> AgentState:
    """Advance to the next sprint after the current one passed.

    Two contract shapes are supported, and they advance differently:

    * **flat contract** — ``sprint_contract`` still holds criteria tagged with
      later ``sprint_id`` values.  The whole contract is kept and the next
      sprint's entries are reset to FAIL, and the workspace is preserved so the
      next sprint continues where this one stopped.
    * **per-step plan** — each plan step owns its criteria and the contract only
      ever holds the current sprint's.  The next step's criteria are loaded here,
      which is what keeps the contract and the execution in sync.
    """
    flat_next = next_sprint_id(state)

    if flat_next is not None:
        contract: list[dict] = []
        for criterion in state.get("sprint_contract") or []:
            item = dict(criterion)
            if int(item.get("sprint_id") or 0) == flat_next:
                item["status"] = "FAIL"
                item["evidence"] = ""
            contract.append(item)
        return {
            **state,
            "current_sprint": flat_next,
            "sprint_contract": contract,
            "retry_count": 0,
            "eval_feedback": None,
            "preserve_workspace": True,
            "sensors_passed": True,
            "error": None,
            "final_verdict": None,
        }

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
        # Keep all passed sprints in the isolated tree until final publication.
        "preserve_workspace": True,
        "sensors_passed": True,
        "final_verdict": None,
        "error": None,
        "code_diff": "",
    }


def handle_replan(state: AgentState) -> AgentState:
    """Bookkeeping for a replan: send the task back to the Planner.

    The graph discards its isolated tree before this node. The Generator
    seeds its next attempt from the frozen origin, never rolling changes
    back onto the developer's working tree.
    """
    stop_reason = state.get("loop_stop_reason") or "unknown"
    writes = state.get("writes_completed", 0)

    codebase_path = state.get("codebase_path", "")
    rolled_back = False
    if codebase_path:
        workspace = SprintWorkspace(codebase_path, state.get("task_id", "default"), 1)
        if state.get("sprint_workspace"):
            rolled_back = workspace.origin_path().is_dir()
        else:
            # Legacy callers that explicitly merged checkpoints have no
            # live sprint tree. Only those need a physical restore.
            rolled_back = workspace.restore_origin()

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
        # The Planner rewrites the plan and sets current_sprint back to 1; that is
        # only valid because the codebase was just rolled back.
        "current_sprint": 1,
        "total_sprints": 1,
        "codebase_rolled_back": rolled_back,
        "eval_feedback": None,
        "preserve_workspace": False,
        "final_verdict": None,
        "sensors_passed": True,
        "sprint_workspace": "",
        "code_diff": "",
    }


def handle_escalation(state: AgentState) -> AgentState:
    """Handle escalation when max retries are exceeded.

    Produces a structured failure report with specific unresolved items.
    """
    contract = active_criteria(state)
    current_sprint = state.get("current_sprint", 1)
    total_sprints = state.get("total_sprints", 1)

    if not contract:
        error_msg = (
            f"Sprint {current_sprint}/{total_sprints} has an empty contract — "
            "the Planner produced no acceptance criteria for it, so there is no "
            "definition of done to work against."
        )
    else:
        unresolved = [c for c in contract if c.get("status") != "PASS"]
        error_msg = (
            f"Sprint {current_sprint}/{total_sprints}: max retries exceeded. "
            "Unresolved criteria:\n"
        )
        for c in unresolved:
            error_msg += f"  - [{c.get('id')}] {c.get('description')}: {c.get('evidence', 'No evidence')}\n"
    if state.get("sensors_passed") is False:
        error_msg += "\nComputational sensors did not pass."
    existing = state.get("error")
    if existing and existing not in error_msg:
        error_msg = f"{existing}\n{error_msg}"

    return {
        **state,
        "error": error_msg,
        "final_verdict": "FAIL",
    }
