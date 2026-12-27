from __future__ import annotations

import difflib
import json
import os
import time
from dataclasses import replace
from pathlib import Path

from langchain_core.messages import HumanMessage, ToolMessage

from src.agents.base import BaseAgent
from src.agents.prompts.generator import (
    BARE_SYSTEM_PROMPT,
    GENERATOR_RETRY_PROMPT,
    GENERATOR_SYSTEM_PROMPT,
    GENERATOR_USER_PROMPT,
)
from src.harness.evaluation.fresh_context import build_diff_text
from src.harness.evaluation.ragas import contexts_from_hits
from src.harness.loop.controller import LoopController
from src.harness.publish_guard import SEED_MANIFEST, is_sensitive_path
from src.harness.safety.hooks import READ_TOOLS, guard_tool_call, is_secret_file
from src.harness.sandbox.session import sandbox_session
from src.harness.workspace import IGNORED_NAMES, SprintWorkspace, remap_into_sprint
from src.tools.file_ops import read_file
from src.tools.registry import registry
from src.workflow.sprints import active_criteria
from src.workflow.state import AgentState


class GeneratorAgent(BaseAgent):
    """Generator: implements code using tools in a loop."""

    MAX_RESULT_CHARS: int = 2000  # Max characters kept from a tool result
    MAX_SUMMARY_CHARS: int = 500  # Max characters kept from final response summary
    # Workspace manifest budgets (paths only, no contents). The manifest
    # exists so the model does not spend tool calls discovering files it
    # could simply be told about — the 2026-10-04 runs read 27 files for
    # 7 writes, much of it directory listing and re-reads.
    MANIFEST_MAX_ENTRIES: int = 200
    MANIFEST_MAX_CHARS: int = 4000
    MANIFEST_COUNT_CAP: int = 5000  # stop counting past this; exactness stops mattering

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.loop_controller = LoopController()

    async def execute(self, state: AgentState) -> AgentState:
        """Implement code to satisfy the sprint contract."""
        sprint_workspace = self._create_sprint_workspace(state)
        task_id = str(state.get("task_id") or "task")
        with sandbox_session(sprint_workspace, task_id=task_id, role="generate"):
            return await self._generate(state, sprint_workspace)

    async def _generate(self, state: AgentState, sprint_workspace: str) -> AgentState:
        """Tool loop for one sprint. pytest and ruff run in the active sandbox."""
        contract = active_criteria(state)
        plan = state.get("plan", [])
        current_sprint = state.get("current_sprint", 1)
        eval_feedback = state.get("eval_feedback")
        codebase_path = state.get("codebase_path", "./toy-repo")

        # Get sprint goal from plan
        sprint_goal = "Implement the requested changes"
        for step in plan:
            if step.get("id") == current_sprint:
                sprint_goal = step.get("description", sprint_goal)
                break

        # Read conventions — unless this is an ablation arm without guides
        # (批次 6.1).  The ablation holds the model fixed and varies the
        # harness, so "no guides" has to really mean no guides.
        profile = state.get("ablation_profile")
        if profile is not None and not profile.guides:
            conventions = "No conventions are provided for this task."
        else:
            conventions_path = f"{codebase_path}/CONVENTIONS.md"
            try:
                conventions = read_file(conventions_path, allowed_workspace=codebase_path)
            except FileNotFoundError:
                conventions = "No conventions found."

        # A planner-less run has no step description. Its only task definition
        # is the original request, with the same workspace and tool boundaries.
        if profile is not None and not profile.planner:
            system = BARE_SYSTEM_PROMPT.format(sprint_workspace=sprint_workspace)
            user = state["request"]
        else:
            feedback = GENERATOR_RETRY_PROMPT.format(eval_feedback=eval_feedback) if eval_feedback else ""
            system = GENERATOR_SYSTEM_PROMPT.format(
                sprint_workspace=sprint_workspace,
                sprint_contract=json.dumps(contract, indent=2),
                conventions=self._truncate(conventions),
                eval_feedback_section=feedback,
            )
            user = GENERATOR_USER_PROMPT.format(
                sprint_number=current_sprint,
                sprint_goal=sprint_goal,
                sprint_workspace=sprint_workspace,
            )
        system += (
            f"\nYou have at most {self.loop_controller.max_iterations} model turns in this attempt. "
            "Group independent tool calls in the same turn. Reserve turns for writing and testing."
        )

        # Workspace manifest: the file list is harness-known context, not
        # something the model should burn tool calls discovering. It is part
        # of the guides layer, so the ablation's no-guides arm omits it —
        # otherwise "bare" would silently include a guide.
        if profile is None or profile.guides:
            user += (
                "\n\n## Workspace files (already known — read only the files you need)\n"
                + self._workspace_manifest(sprint_workspace)
                + "\nDo not spend tool calls listing directories shown above, and "
                "re-reading the same file does not produce new information."
            )

        # Tool-calling loop
        messages = self._build_messages(system, user)
        tool_calls_log: list[dict] = []
        # Per-attempt read-result reuse: an identical read of an unchanged
        # file returns the earlier result instead of re-executing the tool.
        # Any successful write clears the cache, so a re-read after writing
        # always sees fresh content. Errors are never cached.
        read_cache: dict[tuple, str] = {}
        # Contents retrieved via retrieval_search in this attempt, stashed
        # for the persistence side channel's RAGAS-style metrics. The
        # structured hits would otherwise be lost: the trace only keeps the
        # stringified, truncated tool result. Harness-owned state — the
        # Evaluator never receives it (fresh_context forbids the key).
        retrieval_contexts_new: list[str] = []
        iteration = 0

        # A compiled graph can serve overlapping tasks. Keep the template's
        # configured budgets but isolate the clock, repeat counts, and writes.
        controller = replace(self.loop_controller)
        controller.reset_for_new_loop()
        # The client total also includes other tasks and roles. Charge only
        # responses actually received by this attempt.
        attempt_tokens = 0
        stop_reason = "iteration_budget"

        while True:
            # Check the three budgets separately so the stop reason is recorded
            # rather than silently ending the loop with no explanation.
            if not controller.check_iteration_budget(iteration):
                stop_reason = "iteration_budget"
                break
            if not controller.check_token_budget(attempt_tokens):
                stop_reason = "token_budget"
                break
            if not controller.check_timeout():
                stop_reason = "timeout"
                break

            iteration += 1

            # Call LLM with tools
            tools = registry.to_langchain_tools()
            response = await self.record_cost(messages, state, role="generator", tools=tools)

            usage = getattr(response, "usage_metadata", None) or {}
            attempt_tokens += usage.get("total_tokens", 0)

            # If no tool calls, the LLM is done
            if not response.tool_calls:
                # Extract final summary from the response
                summary = response.content if isinstance(response.content, str) else str(response.content)
                tool_calls_log.append({
                    "tool_name": "final_response",
                    "args": {},
                    "result": summary[:self.MAX_SUMMARY_CHARS],
                    "timestamp": time.time(),
                })
                stop_reason = "final_response"
                break

            # Execute each tool call
            messages.append(response)
            for tc in response.tool_calls:
                tool_name = tc["name"]
                tool_args = dict(tc["args"])  # copy to avoid mutating the original
                result_str = ""
                blocked = False

                # Resolve relative paths against sprint workspace so that
                # pre_write_hook sees the correct absolute path and tools
                # read/write in the right directory.
                self._resolve_tool_paths(tool_args, sprint_workspace, codebase_path)

                # Check for repeated actions, then confine every path-bearing tool
                # to the codebase or the sprint workspace.
                action_hash = LoopController.hash_action(tool_name, tool_args)
                if controller.should_force_strategy_change(action_hash, tool_name):
                    result_str = self._blocked_message(tool_name, tool_args)
                    blocked = True
                else:
                    # One guard for every tool: writes go through pre_write_hook,
                    # reads are confined to the workspace or the source codebase,
                    # and test/lint runs must stay inside the workspace.
                    hook_result = guard_tool_call(
                        tool_name,
                        tool_args,
                        sprint_workspace=sprint_workspace,
                        codebase_path=codebase_path,
                    )
                    if hook_result.exit_code != 0:
                        result_str = f"BLOCKED: {hook_result.reason}"
                        blocked = True
                    else:
                        controller.record_action(action_hash)
                        self._confine_tool_args(
                            tool_name, tool_args, sprint_workspace, codebase_path
                        )
                        cache_key = self._read_cache_key(tool_name, tool_args)
                        if cache_key is not None and cache_key in read_cache:
                            result_str = read_cache[cache_key]
                        else:
                            raw_result = None
                            try:
                                raw_result = await self._execute_tool_raw(tool_name, tool_args)
                                result_str = self._tool_result(tool_name, raw_result)
                            except Exception as e:
                                result_str = f"Error: {e}"
                            if tool_name == "retrieval_search" and raw_result is not None:
                                retrieval_contexts_new.extend(contexts_from_hits(raw_result))
                            if not result_str.startswith("Error:"):
                                if cache_key is not None:
                                    read_cache[cache_key] = result_str
                                elif tool_name == "write_file":
                                    # A successful write can change anything
                                    # a later read would return: start clean.
                                    read_cache.clear()
                        if tool_name == "write_file" and not result_str.startswith("Error:"):
                            controller.register_write()

                if blocked:
                    controller.register_block()
                else:
                    controller.register_progress()

                tool_calls_log.append({
                    "tool_name": tool_name,
                    "args": tool_args,
                    "result": result_str,
                    "timestamp": time.time(),
                })

                # Always respond with ToolMessage for each tool_call_id
                messages.append(ToolMessage(
                    content=result_str,
                    tool_call_id=tc["id"],
                ))

            remaining = controller.max_iterations - iteration
            if remaining > 0 and not controller.writes_completed and iteration == controller.max_iterations // 2:
                messages.append(HumanMessage(content=(
                    f"Harness update: {remaining} turns left, no files written. "
                    "Use the information already collected. Write the implementation now and reserve time for tests."
                )))

            # Stalled loop: nothing but blocked calls.  Stop early instead of
            # burning the remaining budget producing nothing — the graph can then
            # replan rather than repeat an attempt that is provably not working.
            if controller.is_stuck():
                stop_reason = "stuck"
                tool_calls_log.append({
                    "tool_name": "loop_aborted",
                    "args": {},
                    "result": (
                        f"Loop aborted after {controller.consecutive_blocks} "
                        "consecutive blocked tool calls with no progress. "
                        "Remaining budget was deliberately not spent."
                    ),
                    "timestamp": time.time(),
                })
                break

        # Compare every sprint to the same input, including on replan. Reads
        # from a changing developer checkout would contaminate the model's diff.
        origin = SprintWorkspace(codebase_path, str(state.get("task_id", "default")), 1).seed_source()
        code_diff = self._compute_diff(sprint_workspace, str(origin))

        writes_completed = controller.writes_completed

        return {
            **state,
            "sprint_workspace": sprint_workspace,
            "code_diff": code_diff,
            # Accumulate across attempts instead of overwriting: with 4 attempts
            # only the last one survived, which made retries impossible to
            # diagnose (缺陷 13).  The Evaluator never sees this field.
            "execution_trace": list(state.get("execution_trace") or []) + tool_calls_log,
            # Retrieved contents accumulated across attempts (deduplicated,
            # order-preserving) for the persistence side channel's metrics.
            "retrieval_contexts": list(
                dict.fromkeys(
                    list(state.get("retrieval_contexts") or []) + retrieval_contexts_new
                )
            ),
            "loop_stop_reason": stop_reason,
            "writes_completed": writes_completed,
            # 0 writes means this attempt changed nothing at all, so retrying the
            # same way cannot help.  Mechanism signal, not a quality score.
            "generator_stuck": writes_completed == 0,
            "error": None,
        }

    def _blocked_message(self, tool_name: str, tool_args: dict) -> str:
        """Build an actionable BLOCKED message.

        A bare "try something else" gives the model nothing to act on — in the
        2026-10-04 runs it simply repeated the identical call and got the
        identical string back, until the budget ran out (缺陷 2 / 缺陷 14).
        """
        target = tool_args.get("path") or tool_args.get("pattern") or ""
        return (
            f"BLOCKED: you already called {tool_name}({target}) "
            f"{self.loop_controller.repeat_threshold} times in this attempt. "
            "Calling it again returns this same message. Pick one: "
            "(a) if you already know the change, call write_file now; "
            "(b) inspect a DIFFERENT file; "
            "(c) if the contract cannot be satisfied, reply with a final message "
            "explaining exactly what is blocking you."
        )

    def _create_sprint_workspace(self, state: AgentState) -> str:
        """Create a seeded sprint workspace by copying existing codebase.

        On the first attempt (retry_count == 0), always reseed from the
        codebase.  On retries, preserve the previous attempt's code so the
        Generator can do targeted fixes instead of rewriting from scratch.
        """
        codebase_path = state.get("codebase_path", "./toy-repo")
        task_id = state.get("task_id", "default")
        sprint = state.get("current_sprint", 1)
        retry_count = state.get("retry_count", 0)
        existing = state.get("sprint_workspace") or ""
        workspace = SprintWorkspace(codebase_path, task_id, sprint)
        # Docker attempt names are assigned by the executor. They cannot be
        # reconstructed from the task ID when a sprint is retried.
        origin = workspace.seed_source()
        if existing and (state.get("preserve_workspace") or retry_count):
            workspace.path = Path(existing)
            if not workspace.path.is_dir():
                raise FileNotFoundError("The previous sprint workspace is no longer available")
            return workspace.create(force_reseed=False, seed_from=origin)
        return workspace.create(force_reseed=(retry_count == 0), seed_from=origin)

    @staticmethod
    def _read_cache_key(tool_name: str, tool_args: dict) -> tuple | None:
        """Identity of a cacheable read, or None for non-read tools.

        Only the arguments that determine the result participate (the
        injected `allowed_workspace` roots are constant within an attempt).
        Values are stringified so a model-supplied ``"2"`` and an integer
        ``2`` for `max_depth` share one entry.
        """
        if tool_name == "read_file":
            return (tool_name, str(tool_args.get("path", "")), str(tool_args.get("offset", 0)))
        if tool_name == "list_directory":
            return (tool_name, str(tool_args.get("path", "")), str(tool_args.get("max_depth", 3)))
        if tool_name == "search_code":
            return (
                tool_name,
                str(tool_args.get("path", "")),
                str(tool_args.get("pattern", "")),
                str(tool_args.get("file_glob", "*.py")),
            )
        return None

    @classmethod
    def _workspace_manifest(cls, sprint_workspace: str) -> str:
        """Relative paths of the workspace files, sorted, secrets excluded.

        Cheaper than a `list_directory` round-trip and already known to the
        harness. Caches and hidden entries are skipped with the same rules
        the workspace seeding uses, plus secret-named files (a manifest
        must not advertise credentials), and the listing is capped so a
        huge tree cannot blow the prompt budget.
        """
        root = Path(sprint_workspace)
        if not root.is_dir():
            return "(workspace not found)"
        entries: list[str] = []
        total = 0
        chars = 0
        exhausted = False
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(
                d for d in dirnames if d not in IGNORED_NAMES and not d.startswith(".")
            )
            for name in sorted(filenames):
                if name.startswith(".") or is_secret_file(name):
                    continue
                rel = (Path(dirpath) / name).relative_to(root).as_posix()
                total += 1
                if (
                    len(entries) < cls.MANIFEST_MAX_ENTRIES
                    and chars + len(rel) + 1 <= cls.MANIFEST_MAX_CHARS
                ):
                    entries.append(rel)
                    chars += len(rel) + 1
                if total >= cls.MANIFEST_COUNT_CAP:
                    exhausted = True
                    break
            if exhausted:
                break
        if not entries:
            return "(empty workspace)"
        text = "\n".join(entries)
        omitted = total - len(entries)
        if omitted > 0:
            suffix = (
                f"\n... ({omitted} more files not shown)"
                if not exhausted
                else "\n... (more files not shown)"
            )
            text += suffix
        return text

    @staticmethod
    def _confine_tool_args(
        tool_name: str,
        tool_args: dict,
        sprint_workspace: str,
        codebase_path: str,
    ) -> None:
        """Inject the read boundary into read-tool arguments (缺陷 20).

        `guard_tool_call` already rejects out-of-boundary reads before
        execution, but the read tools themselves had no `allowed_workspace`
        parameter, so the boundary existed only at this one call site. The
        tools now enforce the same roots themselves, and the roots are
        overwritten here — never taken from the model — so a model-supplied
        `allowed_workspace` cannot widen its own boundary. Both roots are
        injected because the guard legitimately allows reads from the
        original codebase as well as the sprint workspace.
        """
        if tool_name in READ_TOOLS:
            tool_args["allowed_workspace"] = (sprint_workspace, codebase_path)
        elif tool_name in {"run_tests", "run_lint"}:
            tool_args["allowed_workspace"] = sprint_workspace

    @staticmethod
    def _resolve_tool_paths(tool_args: dict, sprint_workspace: str, codebase_path: str = "") -> None:
        """Point every path argument at the sprint workspace.

        Two cases, and the second one was missing until 2026-10-05:

        * **relative** (``src/models/tag.py``) — resolved against the workspace.
          Without this ``pre_write_hook`` compares a CWD-relative resolve against
          the workspace and rejects the write.
        * **absolute, into the original codebase** (``/tmp/af-ab/clean-toy/...``)
          — remapped into the workspace.  The Generator is given both paths, and
          measurement showed it spent **61% of its file reads on the original**
          (187/305 calls in one run, 156/262 in another): reading a copy it
          cannot change, burning the budget, and looking at the pre-sprint state.
        """
        if "path" not in tool_args:
            return

        raw = tool_args["path"]
        if not isinstance(raw, str) or not raw:
            return

        # "Absolute" must not be host-only: on a Windows dev machine a
        # POSIX-style path the model emits (/tmp/...) is not absolute to
        # Path() and would slip past the remap below, pointing reads back
        # at the original codebase — the defect-19 failure this fixes.
        looks_absolute = (
            Path(raw).is_absolute()
            or raw.startswith(("/", "\\"))
            or (len(raw) > 2 and raw[1] == ":" and raw[2] in "/\\")
        )
        if not looks_absolute:
            tool_args["path"] = str(Path(sprint_workspace) / raw)
            return

        remapped = remap_into_sprint(raw, codebase_path, sprint_workspace)
        if remapped is not None:
            tool_args["path"] = remapped

    async def _execute_tool_raw(self, tool_name: str, tool_args: dict):
        """Execute a tool and return its raw result (no stringification)."""
        return await registry.execute(tool_name, **tool_args)

    @classmethod
    def _tool_result(cls, tool_name: str, result: object) -> str:
        text = str(result)
        # read_file already caps its own pages. Keep the continuation marker.
        if tool_name == "read_file" or len(text) <= cls.MAX_RESULT_CHARS:
            return text
        marker = "\n[Output truncated]\n"
        half = (cls.MAX_RESULT_CHARS - len(marker)) // 2
        return text[:half] + marker + text[-half:]

    async def _execute_tool(self, tool_name: str, tool_args: dict) -> str:
        """Execute a tool and return the result string."""
        try:
            result = await self._execute_tool_raw(tool_name, tool_args)
            return self._tool_result(tool_name, result)
        except Exception as e:
            return f"Error: {e}"

    def _compute_diff(self, sprint_workspace: str, codebase_path: str) -> str:
        """Compute the diff between sprint_workspace and codebase_path.

        Emits a manifest of every changed file followed by the unified diff, so the
        Evaluator can tell "this file did not change" apart from "this file was
        cut off" (缺陷 12).  Includes modifications, additions and deletions: new
        files use ``--- /dev/null`` and removed files use ``+++ /dev/null``.
        """
        entries: list[tuple[str, str, str]] = []
        workspace_files = _iter_text_files(sprint_workspace)
        codebase_files = _iter_text_files(codebase_path) if os.path.isdir(codebase_path) else {}

        for rel_path, new_content in workspace_files.items():
            old_content = codebase_files.get(rel_path)
            if old_content is None:
                status = "A"
                diff_lines = difflib.unified_diff(
                    [],
                    new_content.splitlines(keepends=True),
                    fromfile="/dev/null",
                    tofile=f"b/{rel_path}",
                )
            elif old_content == new_content:
                continue
            else:
                status = "M"
                diff_lines = difflib.unified_diff(
                    old_content.splitlines(keepends=True),
                    new_content.splitlines(keepends=True),
                    fromfile=f"a/{rel_path}",
                    tofile=f"b/{rel_path}",
                )
            diff_str = "".join(diff_lines)
            if diff_str:
                entries.append((status, rel_path, diff_str))

        for rel_path, old_content in codebase_files.items():
            if rel_path in workspace_files:
                continue
            diff_lines = difflib.unified_diff(
                old_content.splitlines(keepends=True),
                [],
                fromfile=f"a/{rel_path}",
                tofile="/dev/null",
            )
            diff_str = "".join(diff_lines)
            if diff_str:
                entries.append(("D", rel_path, diff_str))

        entries.sort(key=lambda e: e[1])
        return build_diff_text(entries)


_DIFF_SKIP_DIRS = frozenset({
    "__pycache__", ".git", "node_modules", ".pytest_cache", ".venv", "venv", "dist", "build",
})


def _iter_text_files(root: str) -> dict[str, str]:
    """Map relative path to UTF-8 text for files under root."""
    found: dict[str, str] = {}
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _DIFF_SKIP_DIRS and not d.startswith(".")]
        for fname in files:
            if fname.endswith(".pyc") or fname == SEED_MANIFEST:
                continue
            full = os.path.join(dirpath, fname)
            if os.path.islink(full) or is_secret_file(full) or is_sensitive_path(os.path.relpath(full, root)):
                continue
            try:
                with open(full, encoding="utf-8") as handle:
                    found[os.path.relpath(full, root)] = handle.read()
            except (UnicodeDecodeError, PermissionError, OSError):
                continue
    return found
