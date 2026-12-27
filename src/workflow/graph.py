from __future__ import annotations

import asyncio
import logging
import os
import time
from pathlib import Path

from langgraph.graph import END, StateGraph

# Ensure all tool modules are imported so their registry.register() calls execute
# before any agent calls registry.to_langchain_tools().  The individual imports
# in agents/planner.py, agents/generator.py, agents/evaluator.py cover file_ops
# and test_ops, but code_ops (search_code) is not imported by the Generator's
# dependency chain.  Importing the modules here guarantees the full tool set is
# available when the LLM requests tool schemas.
import src.tools.code_ops  # noqa: F401
import src.tools.file_ops  # noqa: F401
import src.tools.retrieval_ops  # noqa: F401
import src.tools.test_ops  # noqa: F401
from src.agents.evaluator import EvaluatorAgent
from src.agents.generator import GeneratorAgent
from src.agents.planner import PlannerAgent
from src.harness.ablation.profiles import FULL, AblationProfile, resolve_profile
from src.harness.evaluation.rubric import weighted_score
from src.harness.observability.cost import CostTracker  # noqa: I001
from src.harness.observability.trace import ToolCallRecord, TraceCollector, TraceSummary
from src.harness.publish_guard import PublishRejectedError
from src.harness.safety.rule_of_two import enforce_tool_set
from src.harness.workspace import SprintWorkspace, task_workspace_scope
from src.llm.client import LLMClient
from src.retrieval.context import project_path_var, retrieval_enabled
from src.retrieval.indexer import discard_upload_index
from src.storage.persistence import default_recorder as persistence
from src.tools.registry import registry
from src.workflow.edges import (
    handle_escalation,
    handle_next_sprint,
    handle_replan,
    route_after_evaluate,
)
from src.workflow.state import AgentState, validate_or_raise

logger = logging.getLogger(__name__)


def _discard_workspace(state: AgentState) -> None:
    """Drop a sprint workspace when the run stops without a passing merge."""
    sprint_workspace = state.get("sprint_workspace") or ""
    if not sprint_workspace:
        return
    workspace = SprintWorkspace(
        state.get("codebase_path", ""),
        state.get("task_id", "default"),
        state.get("current_sprint", 1),
    )
    workspace.path = type(workspace.path)(sprint_workspace)
    workspace.discard()


def _route_after_plan(state: AgentState) -> str:
    """Stop the graph when planning fails. There is no workspace to merge yet."""
    if state.get("error"):
        return "end"
    return "generate"


def _route_after_generate(state: AgentState) -> str:
    """Stop without merging when generation fails after a workspace was created."""
    if state.get("error"):
        _discard_workspace(state)
        return "end"
    return "evaluate"


def _route_and_cleanup(state: AgentState) -> str:
    """Route after evaluation AND handle sprint workspace lifecycle."""
    route = route_after_evaluate(state)

    # Ablation arms without a loop get exactly one attempt per sprint, and
    # whatever they produced is merged so it can be measured (批次 6.1).
    #
    # Two things this must NOT do:
    #
    # * it must not block ``next_sprint``.  The first version forced "end" for
    #   every route, so a planner-armed arm only ever executed Sprint 1 — and
    #   the feature under test lived in Sprint 2, so the arm measured nothing
    #   about guides at all.  The pilot caught it (`sprint=1/2`, `many_to_many
    #   =False`).
    # * it must not let the output be discarded.  Without the "end" fallback a
    #   contract-less arm would hit the empty-contract escalate branch and have
    #   its workspace deleted before anyone could measure it — the measurement
    #   would then say "produced nothing" when it actually produced something
    #   unusable, which is a different claim.
    profile = state.get("ablation_profile")
    if profile is not None and not profile.loop and not state.get("error") and route in {
        "generate", "replan", "escalate",
    }:
        route = "end"

    sprint_workspace = state.get("sprint_workspace", "")

    if sprint_workspace:
        codebase_path = state.get("codebase_path", "")
        task_id = state.get("task_id", "default")
        sprint = state.get("current_sprint", 1)
        workspace = SprintWorkspace(codebase_path, task_id, sprint)
        workspace.path = type(workspace.path)(sprint_workspace)

        if route in ("escalate", "replan"):
            # escalate: retries exhausted — give up.
            # replan:  the approach was wrong, so the partial code is worthless;
            #          start the next attempt from a clean seed.
            workspace.discard()
            logger.info("Sprint %d %s — workspace discarded", sprint, route.upper())
        # route == "end": the publish node owns the workspace and turns it into a
        #   result branch.  Merging here would edit the working tree, which the
        #   accepted-result contract forbids.
        # generate/next_sprint keep the same tree and original seed manifest.

    return route


#: Which PGE role owns each graph node.  Also the key the CostTracker files
#: usage under, which is how a node's token delta is measured.
_ROLE_BY_NODE = {"plan": "planner", "generate": "generator", "evaluate": "evaluator"}


def _role_tokens(state: AgentState, role: str) -> int:
    """Total tokens recorded for ``role`` so far."""
    tracker = state.get("cost_tracker")
    if tracker is None:
        return 0
    return int((tracker.get_breakdown().get(role) or {}).get("tokens", 0))


def _append_trace_step(
    before: AgentState,
    node_name: str,
    after: AgentState,
    *,
    duration_ms: int = 0,
    tokens_used: int = 0,
) -> None:
    """Append one structured step to the run's TraceCollector (section 6.1).

    ``generate`` is the only node that calls tools, so its tool calls are taken
    from the *delta* of ``execution_trace`` — that list is cumulative across the
    whole run, and a step must describe this attempt only.

    ``tokens_used`` is passed in rather than measured here: ``before`` and
    ``after`` share the same ``CostTracker`` instance (state carries it by
    reference), so reading it from both would always yield a delta of zero.
    """
    collector = after.get("trace_collector")
    if collector is None:
        return

    tool_calls = []
    if node_name == "generate":
        already_seen = len(before.get("execution_trace") or [])
        for call in (after.get("execution_trace") or [])[already_seen:]:
            if isinstance(call, dict):
                tool_calls.append(
                    ToolCallRecord(
                        tool=str(call.get("tool_name", "")),
                        args=call.get("args") or {},
                        result=str(call.get("result", "")),
                    )
                )

    verdict = ""
    score = 0.0
    if node_name == "evaluate":
        verdict = str(after.get("final_verdict") or "")
        score = weighted_score(after.get("dimension_scores") or {})

    collector.add_step(
        agent=_ROLE_BY_NODE[node_name],
        action=node_name,
        tool_calls=tool_calls,
        duration_ms=duration_ms,
        tokens_used=tokens_used,
        sprint=after.get("current_sprint", 1),
        verdict=verdict,
        score=score,
    )


def _traced(node_name: str, node, hook=None):
    """Wrap a graph node: run it, record a trace step, then persist.

    Two side channels, both of which must stay side channels:

    * the **trace** — the structured record that makes replay possible (批次 3.1);
    * **persistence** — the database write, via a ``PersistenceRecorder`` method
      that never raises, so a database outage cannot change what the graph does.

    Neither is allowed to affect the node's result, and neither can raise: a
    broken trace recorder must not be able to take down a PGE run.

    Validation is the exception, deliberately: it is not a side channel but
    a correctness gate on the state every later node will trust, so a
    violation raises instead of being logged and waved through.
    """

    async def wrapped(state: AgentState) -> AgentState:
        role = _ROLE_BY_NODE[node_name]
        started = time.monotonic()
        tokens_before = _role_tokens(state, role)

        result = await node(state)
        validate_or_raise(result)
        elapsed_ms = int((time.monotonic() - started) * 1000)

        try:
            _append_trace_step(
                state,
                node_name,
                result,
                duration_ms=elapsed_ms,
                tokens_used=max(0, _role_tokens(result, role) - tokens_before),
            )
        except Exception:
            logger.warning("Trace step for %r could not be recorded", node_name, exc_info=True)

        if hook is not None:
            await hook(result)
        return result

    return wrapped


def publish_branch(state: AgentState) -> AgentState:
    """Commit a passing workspace onto its own branch and drop the temp dir."""
    sprint_workspace = state.get("sprint_workspace") or ""
    if not sprint_workspace:
        return {**state, "result_branch": "", "error": "No sprint workspace to publish", "final_verdict": "FAIL"}
    workspace = SprintWorkspace(
        state.get("codebase_path", ""),
        state.get("task_id", "default"),
        int(state.get("current_sprint") or 1),
    )
    workspace.path = Path(sprint_workspace)
    from src.harness.deadline import DeadlineExceededError, deadline_exceeded
    from src.llm.errors import MESSAGES

    if deadline_exceeded():
        return {
            **state,
            "error": MESSAGES["execution_timeout"],
            "error_code": "execution_timeout",
            "final_verdict": "FAIL",
            "result_branch": "",
        }
    try:
        branch = workspace.publish()
    except DeadlineExceededError as exc:
        logger.error("Refusing to accept a branch after the PGE deadline")
        branch = exc.branch or ""
        message = MESSAGES["execution_timeout"]
        if branch:
            message += f" Branch {branch} was left for inspection and is not an accepted result."
        return {
            **state,
            "error": message,
            "error_code": "execution_timeout",
            "final_verdict": "FAIL",
            "result_branch": branch,
            "residual_branch": branch,
        }
    except PublishRejectedError as exc:
        logger.warning("Rejected sprint publication")
        return {
            **state, "error_code": exc.code, "final_verdict": "FAIL",
            "error": "The proposed changes could not be published. Verify the Git baseline and the workspace changes.",
            "result_branch": "", "residual_branch": exc.branch or "",
        }
    except Exception:
        logger.error("Failed to publish sprint workspace")
        return {**state, "error": "Failed to publish branch", "final_verdict": "FAIL"}
    finally:
        workspace.discard()
    if deadline_exceeded():
        logger.error("Publish finished after the PGE deadline and was not accepted")
        message = (
            f"{MESSAGES['execution_timeout']} Branch {branch} was left for inspection "
            "and is not an accepted result."
        )
        return {
            **state,
            "error": message,
            "error_code": "execution_timeout",
            "final_verdict": "FAIL",
            "result_branch": branch,
            "residual_branch": branch,
        }
    logger.info("Published passing run to %s", branch)
    return {**state, "result_branch": branch, "error": None}


def build_graph(profile: AblationProfile | None = None) -> StateGraph:
    """Build the LangGraph StateGraph for the PGE loop.

    The graph IS the PGE loop (section 3.1):
    plan → generate → evaluate → conditional edge (end/generate/escalate)

    ``profile`` selects an ablation arm (批次 6.1).  The full harness is built
    exactly as before; a reduced arm simply does not get the nodes it cannot
    reach (no Planner ⇒ no ``plan``, no ``replan``; no loop ⇒ no
    ``next_sprint``).  Leaving unreachable nodes in would mean the graph claims
    something no reader can verify, and it is what broke compilation the first
    time — ``replan`` had an edge to a ``plan`` node that did not exist.
    """
    profile = profile or FULL
    enforce_tool_set(registry.get_tool_names())

    llm = LLMClient()
    planner = PlannerAgent(llm)
    generator = GeneratorAgent(llm)
    evaluator = EvaluatorAgent(llm)

    graph = StateGraph(AgentState)

    # Add nodes with safe_execute for error handling.
    # A planner-less ablation arm does not get the node at all: leaving it in
    # would mean shipping an unreachable node, and "unreachable" is a claim
    # nobody can check by reading the graph.
    if profile.planner:
        graph.add_node("plan", _traced("plan", planner.safe_execute, persistence.plan_recorded))
    graph.add_node("generate", _traced("generate", generator.safe_execute))
    graph.add_node(
        "evaluate", _traced("evaluate", evaluator.safe_execute, persistence.evaluation_recorded)
    )
    graph.add_node("escalate", handle_escalation)
    # A passing run is not merged into the working tree: it is published onto its
    # own result branch and the temp workspace is dropped.
    graph.add_node("publish", publish_branch)

    #: Which routes this arm can actually take.  Only reachable nodes are added
    #: and only reachable routes are wired.
    routes: dict[str, str] = {
        "end": "publish",
        "generate": "generate",
        "escalate": "escalate",
    }

    if profile.planner:
        # Replanning means "go back to the Planner with a new approach", so it
        # only exists when there is a Planner to go back to.
        graph.add_node("replan", handle_replan)
        graph.add_edge("replan", "plan")
        routes["replan"] = "replan"

    if profile.planner:
        # Advancing to the next sprint is a property of having a *plan*, not of
        # having a retry loop.  A planner-armed arm without a loop still runs
        # every sprint — each with exactly one attempt.
        graph.add_node("next_sprint", handle_next_sprint)
        graph.add_edge("next_sprint", "generate")
        routes["next_sprint"] = "next_sprint"

    # Add edges
    if profile.planner:
        graph.set_entry_point("plan")
        graph.add_conditional_edges(
            "plan",
            _route_after_plan,
            {"generate": "generate", "end": END},
        )
    else:
        # 消融 arm「裸 LLM」：没有 Planner，也就没有合同。
        graph.set_entry_point("generate")
    graph.add_conditional_edges(
        "generate",
        _route_after_generate,
        {"evaluate": "evaluate", "end": END},
    )

    # Conditional routing after evaluation (with workspace cleanup)
    graph.add_conditional_edges("evaluate", _route_and_cleanup, routes)

    graph.add_edge("publish", END)
    graph.add_edge("escalate", END)

    return graph


# Compiled graphs, one per ablation arm.  A single global would silently reuse
# whichever arm was compiled first, which is the kind of bug that quietly
# invalidates an experiment.
_compiled_graphs: dict[str, object] = {}


def get_compiled_graph(profile: AblationProfile | None = None):
    """Get or compile the StateGraph for ``profile``."""
    profile = profile or FULL
    if profile.name not in _compiled_graphs:
        _compiled_graphs[profile.name] = build_graph(profile).compile()
    return _compiled_graphs[profile.name]


def _build_trace_summary(
    collector: TraceCollector,
    final_state: AgentState,
    *,
    duration_ms: int,
    total_tokens: int,
) -> TraceSummary:
    """Summary statistics for a finished run (design doc 6.1).

    ``sprint_retries`` is derived from the trace rather than from a counter:
    every extra ``evaluate`` step on a sprint number is one more attempt at it.
    """
    evaluations_per_sprint: dict[int, int] = {}
    for step in collector.timeline:
        if step.action == "evaluate" and step.sprint is not None:
            evaluations_per_sprint[step.sprint] = evaluations_per_sprint.get(step.sprint, 0) + 1

    verdict = final_state.get("final_verdict") or ""
    succeeded = verdict in ("PASS", "PASS_WITH_WARNINGS") and not final_state.get("error")
    sprints_completed = (
        int(final_state.get("total_sprints", 1))
        if succeeded
        else max(0, int(final_state.get("current_sprint", 1)) - 1)
    )

    return TraceSummary(
        total_steps=len(collector.timeline),
        total_duration_ms=duration_ms,
        total_tokens=total_tokens,
        sprints_completed=sprints_completed,
        sprint_retries=sum(max(0, count - 1) for count in evaluations_per_sprint.values()),
        final_verdict=verdict,
    )


async def run_task(
    request: str,
    codebase_path: str,
    task_id: str = "",
    *,
    ablation: str | None = None,
    max_total_tokens: int | None = None,
) -> AgentState:
    """Run a complete PGE task.

    This is the main entry point for task execution.  ``ablation`` selects an
    ablation arm by name (批次 6.1); the default is the full harness.

    Required configuration and the sandbox are checked before any model call.
    Retrieval failure is recorded and does not by itself fail the task.
    """
    import uuid

    from src.config import settings
    from src.harness.deadline import DeadlineExceededError, bind_deadline, deadline_exceeded, reset_deadline
    from src.workflow.failures import TaskFailureError, failed_state
    from src.workflow.preflight import assess_retrieval, require_pge_ready

    if not task_id:
        task_id = str(uuid.uuid4())

    if max_total_tokens is not None and (type(max_total_tokens) is not int or max_total_tokens <= 0):
        raise ValueError("max_total_tokens must be positive")
    budget = settings.TASK_TOKEN_BUDGET
    if max_total_tokens is not None:
        budget = min(budget, max_total_tokens) if budget else max_total_tokens

    profile = resolve_profile(ablation)
    logger.info("Starting task %s (ablation=%s: %s)", task_id, profile.name, profile.describes())
    try:
        require_pge_ready()
    except TaskFailureError as exc:
        logger.error("Task %s failed with %s", task_id, exc.code)
        return failed_state(task_id=task_id, codebase_path=codebase_path, code=exc.code, message=str(exc))

    degradations = await assess_retrieval(codebase_path)
    deadline_token = bind_deadline(settings.TIMEOUT_SECONDS)
    project_token = project_path_var.set(os.path.abspath(codebase_path))
    retrieval_token = retrieval_enabled.set(not degradations)
    cost_tracker = CostTracker(token_budget=budget)
    started_at = time.monotonic()
    trace_collector = TraceCollector()
    trace_collector.start_trace(task_id)

    initial_state: AgentState = {
        "request": request,
        "plan": [],
        "sprint_contract": [],
        "execution_trace": [],
        "code_diff": "",
        "eval_feedback": None,
        "retry_count": 0,
        "task_id": task_id,
        "codebase_path": codebase_path,
        "sprint_workspace": "",
        "current_sprint": 1,
        "total_sprints": 1,
        "preserve_workspace": False,
        "result_branch": "",
        "final_verdict": None,
        "sensors_passed": True,
        "dimension_scores": {},
        "blocking_issues": [],
        "loop_stop_reason": "",
        "writes_completed": 0,
        "generator_stuck": False,
        "replan_count": 0,
        "replan_reason": None,
        "codebase_rolled_back": False,
        "error": None,
        "degradations": degradations,
        "cost_tracker": cost_tracker,
        "trace_collector": trace_collector,
        "structured_trace": {},
        "ablation_profile": profile,
    }
    try:
        await persistence.task_started(task_id=task_id, intent=request, codebase_path=codebase_path)
        validate_or_raise(initial_state)
        # No ablation arm means the default graph; the zero-argument call is also
        # what the fault-injection tests patch.
        graph = get_compiled_graph() if ablation is None else get_compiled_graph(profile)
        try:
            with task_workspace_scope():
                final_state = await asyncio.wait_for(graph.ainvoke(initial_state), timeout=settings.TIMEOUT_SECONDS)
        except (TimeoutError, DeadlineExceededError) as exc:
            logger.error("Task %s failed with execution_timeout", task_id)
            final_state = failed_state(
                task_id=task_id,
                codebase_path=codebase_path,
                code="execution_timeout",
                degradations=degradations,
                result_branch=getattr(exc, "branch", None),
            )
        else:
            if deadline_exceeded() or final_state.get("error_code") == "execution_timeout":
                logger.error("Task %s finished after the deadline and was not accepted", task_id)
                final_state = failed_state(
                    task_id=task_id,
                    codebase_path=codebase_path,
                    code="execution_timeout",
                    degradations=degradations,
                    result_branch=final_state.get("result_branch") or final_state.get("residual_branch"),
                )
    finally:
        retrieval_enabled.reset(retrieval_token)
        project_path_var.reset(project_token)
        reset_deadline(deadline_token)
        if not degradations:
            await discard_upload_index(os.path.abspath(codebase_path))

    final_state["degradations"] = degradations
    final_state = _settle_outcome(final_state)
    final_state["cost_breakdown"] = cost_tracker.get_breakdown()

    duration_ms = int((time.monotonic() - started_at) * 1000)

    # Finalize the structured trace.  This is what gets persisted, and what the
    # replay endpoint reads back — the raw `execution_trace` stays the
    # Generator's own log and is not what `traces.trace_data` holds.
    total_tokens = int((final_state["cost_breakdown"].get("total") or {}).get("tokens", 0))
    trace_collector.finalize(
        _build_trace_summary(
            trace_collector, final_state, duration_ms=duration_ms, total_tokens=total_tokens
        )
    )
    final_state["structured_trace"] = trace_collector.to_dict()

    await persistence.task_finished(final_state, duration_ms=duration_ms)

    if final_state.get("error"):
        final_state["trace"] = None
        logger.error("Task %s failed with %s", task_id, final_state.get("error_code"))
    else:
        final_state["trace"] = trace_collector.to_dict()
        logger.info("Task %s completed with verdict: %s", task_id, final_state.get("final_verdict"))
    final_state.pop("trace_collector", None)
    final_state.pop("request", None)
    return final_state


def _settle_outcome(state: AgentState) -> AgentState:
    """Keep a failure from being reported as PASS, and drop raw exception text."""
    from src.llm.errors import MESSAGES

    code = state.get("error_code")
    error = state.get("error")
    if error and not code:
        from src.workflow.failures import classify_text

        code, error = classify_text(str(error))
        state["error_code"] = code
        state["error"] = error
    if error or code:
        verdict = state.get("final_verdict") or ""
        if not verdict or verdict.startswith("PASS"):
            state["final_verdict"] = "FAIL"
        state["acceptance"] = "failed"
        state["note"] = state.get("error") or MESSAGES["task_failed"]
        state["trace"] = None
    elif state.get("final_verdict") == "FAIL":
        state["error_code"] = "evaluation_failed"
        state["error"] = MESSAGES["evaluation_failed"]
        state["acceptance"] = "failed"
        state["note"] = MESSAGES["evaluation_failed"]
        state["trace"] = None
    return state
