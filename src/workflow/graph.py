from __future__ import annotations

import logging
import time

from langgraph.graph import END, StateGraph

# Ensure all tool modules are imported so their registry.register() calls execute
# before any agent calls registry.to_langchain_tools().  The individual imports
# in agents/planner.py, agents/generator.py, agents/evaluator.py cover file_ops
# and test_ops, but code_ops (search_code) is not imported by the Generator's
# dependency chain.  Importing the modules here guarantees the full tool set is
# available when the LLM requests tool schemas.
import src.tools.code_ops  # noqa: F401
import src.tools.file_ops  # noqa: F401
import src.tools.test_ops  # noqa: F401
from src.agents.evaluator import EvaluatorAgent
from src.agents.generator import GeneratorAgent
from src.agents.planner import PlannerAgent
from src.harness.evaluation.rubric import weighted_score
from src.harness.observability.cost import CostTracker  # noqa: I001
from src.harness.observability.trace import ToolCallRecord, TraceCollector, TraceSummary
from src.harness.workspace import SprintWorkspace
from src.llm.client import LLMClient
from src.storage.persistence import default_recorder as persistence
from src.workflow.edges import (
    handle_escalation,
    handle_next_sprint,
    handle_replan,
    route_after_evaluate,
)
from src.workflow.state import AgentState

logger = logging.getLogger(__name__)


def _route_and_cleanup(state: AgentState) -> str:
    """Route after evaluation AND handle sprint workspace lifecycle."""
    route = route_after_evaluate(state)
    sprint_workspace = state.get("sprint_workspace", "")

    if sprint_workspace:
        codebase_path = state.get("codebase_path", "")
        task_id = state.get("task_id", "default")
        sprint = state.get("current_sprint", 1)

        if route == "end":
            # Final sprint PASSED: merge workspace back to codebase
            workspace = SprintWorkspace(codebase_path, task_id, sprint)
            workspace.path = type(workspace.path)(sprint_workspace)
            workspace.merge()
            logger.info("Sprint %d PASSED — workspace merged", sprint)
        elif route == "next_sprint":
            # Intermediate sprint PASSED: merge as a checkpoint so the next sprint
            # seeds from a codebase that already contains this sprint's work.
            workspace = SprintWorkspace(codebase_path, task_id, sprint)
            workspace.path = type(workspace.path)(sprint_workspace)
            workspace.merge()
            logger.info("Sprint %d PASSED — merged, advancing to next sprint", sprint)
        elif route in ("escalate", "replan"):
            # escalate: retries exhausted — give up.
            # replan:  the approach was wrong, so the partial code is worthless;
            #          start the next attempt from a clean seed.
            workspace = SprintWorkspace(codebase_path, task_id, sprint)
            workspace.path = type(workspace.path)(sprint_workspace)
            workspace.discard()
            logger.info("Sprint %d %s — workspace discarded", sprint, route.upper())
        # route == "generate": keep workspace for next iteration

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
    """

    async def wrapped(state: AgentState) -> AgentState:
        role = _ROLE_BY_NODE[node_name]
        started = time.monotonic()
        tokens_before = _role_tokens(state, role)

        result = await node(state)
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


def build_graph() -> StateGraph:
    """Build the LangGraph StateGraph for the PGE loop.

    The graph IS the PGE loop (section 3.1):
    plan → generate → evaluate → conditional edge (end/generate/escalate)
    """
    llm = LLMClient()
    planner = PlannerAgent(llm)
    generator = GeneratorAgent(llm)
    evaluator = EvaluatorAgent(llm)

    graph = StateGraph(AgentState)

    # Add nodes with safe_execute for error handling
    graph.add_node("plan", _traced("plan", planner.safe_execute, persistence.plan_recorded))
    graph.add_node("generate", _traced("generate", generator.safe_execute))
    graph.add_node(
        "evaluate", _traced("evaluate", evaluator.safe_execute, persistence.evaluation_recorded)
    )
    graph.add_node("escalate", handle_escalation)
    graph.add_node("replan", handle_replan)
    graph.add_node("next_sprint", handle_next_sprint)

    # Add edges
    graph.set_entry_point("plan")
    graph.add_edge("plan", "generate")
    graph.add_edge("generate", "evaluate")

    # Conditional routing after evaluation (with workspace cleanup)
    graph.add_conditional_edges(
        "evaluate",
        _route_and_cleanup,
        {
            "end": END,
            "generate": "generate",
            "replan": "replan",
            "escalate": "escalate",
            "next_sprint": "next_sprint",
        },
    )

    # Replan sends the task back to the Planner with a new approach.
    graph.add_edge("replan", "plan")
    # An intermediate sprint that passed advances the loop to the next sprint.
    graph.add_edge("next_sprint", "generate")
    graph.add_edge("escalate", END)

    return graph


# Compiled graph singleton
_compiled_graph = None


def get_compiled_graph():
    """Get or compile the StateGraph."""
    global _compiled_graph
    if _compiled_graph is None:
        graph = build_graph()
        _compiled_graph = graph.compile()
    return _compiled_graph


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


async def run_task(request: str, codebase_path: str, task_id: str = "") -> AgentState:
    """Run a complete PGE task.

    This is the main entry point for task execution.
    """
    import uuid

    if not task_id:
        task_id = str(uuid.uuid4())

    logger.info("Starting task %s", task_id)

    cost_tracker = CostTracker()
    started_at = time.monotonic()
    trace_collector = TraceCollector()
    trace_collector.start_trace(task_id)

    # Idempotent: the API layer may already have created this row.
    await persistence.task_started(task_id=task_id, intent=request, codebase_path=codebase_path)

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
        "final_verdict": None,
        "dimension_scores": {},
        "blocking_issues": [],
        "loop_stop_reason": "",
        "writes_completed": 0,
        "generator_stuck": False,
        "replan_count": 0,
        "replan_reason": None,
        "codebase_rolled_back": False,
        "error": None,
        "cost_tracker": cost_tracker,
        "trace_collector": trace_collector,
        "structured_trace": {},
    }

    graph = get_compiled_graph()
    final_state = await graph.ainvoke(initial_state)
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
        logger.error("Task %s failed: %s", task_id, final_state["error"])
    else:
        logger.info("Task %s completed with verdict: %s", task_id, final_state.get("final_verdict"))

    return final_state
