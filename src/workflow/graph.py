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
from src.harness.observability.cost import CostTracker  # noqa: I001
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


def _recording(node, hook):
    """Wrap a graph node so its result is also written to the database.

    The hook is a :class:`~src.storage.persistence.PersistenceRecorder` method,
    and it never raises — persistence is a side channel, so a database outage
    must not change what the graph does.  Only nodes that produce something
    worth persisting are wrapped; ``generate`` is not, because its output is
    already carried into the evaluation that follows it.
    """

    async def wrapped(state: AgentState) -> AgentState:
        result = await node(state)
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
    graph.add_node("plan", _recording(planner.safe_execute, persistence.plan_recorded))
    graph.add_node("generate", generator.safe_execute)
    graph.add_node("evaluate", _recording(evaluator.safe_execute, persistence.evaluation_recorded))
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
    }

    graph = get_compiled_graph()
    final_state = await graph.ainvoke(initial_state)
    final_state["cost_breakdown"] = cost_tracker.get_breakdown()

    duration_ms = int((time.monotonic() - started_at) * 1000)
    await persistence.task_finished(final_state, duration_ms=duration_ms)

    if final_state.get("error"):
        logger.error("Task %s failed: %s", task_id, final_state["error"])
    else:
        logger.info("Task %s completed with verdict: %s", task_id, final_state.get("final_verdict"))

    return final_state
