"""Replay a recorded execution (design doc 6.2).

What "replay" means here, and why
---------------------------------
Re-running the whole PGE loop would need the API, cost money, and produce
different text — an LLM is not deterministic.  So replay is defined as the two
things that *are* checkable:

1. **Structural comparison.**  :func:`trace_skeleton` reduces a trace to the
   sequence of ``(agent, action, sprint, tool names)``.  That sequence is the
   "behaviour" that has to match.  ``thought`` and ``result`` are recorded but
   never compared — comparing them would make replay fail every time, which is
   the same as having no replay at all.

2. **Read-only re-execution.**  Tool calls whose annotation says
   ``readOnlyHint: true`` are re-run with their recorded arguments, and the
   results are compared.  Everything else is **skipped and reported as skipped**:
   replay must never mutate anything.

Step 2 is where the annotation table earns its keep.  It is not documentation —
it is the input that decides what is safe to re-run, which is why
``tests/unit/test_tool_safety.py`` measures those annotations against the tools'
real behaviour.
"""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field

from src.harness.safety.annotations import TOOL_ANNOTATIONS
from src.harness.workspace import rebase_workspace_path

logger = logging.getLogger(__name__)

#: Cap on how many tool calls a single replay will re-execute.  A long run can
#: hold hundreds; re-running all of them would make the endpoint slow enough to
#: be useless, and the point is a sample, not exhaustiveness.
DEFAULT_MAX_CALLS = 100

#: Argument names that hold filesystem paths, and so may need rebasing.
_PATH_ARG_NAMES = ("path", "file_path", "workspace", "allowed_workspace")

#: Verdicts a replay can reach.
#:
#: ``STALE`` rather than ``DIVERGED`` on purpose.  Replay re-executes *tools*,
#: not agents, so a result that differs does not mean "the run behaved
#: differently" — it means the recorded observation no longer holds against the
#: workspace it was given.  On 2026-10-05 a real trace replayed against the
#: merged codebase produced 51 mismatches for exactly that reason: every file
#: the Generator had read mid-sprint had changed by the end of the run.  Calling
#: that "diverged" would claim more than was measured.
CONSISTENT = "CONSISTENT"
CONSISTENT_PARTIAL = "CONSISTENT_PARTIAL"
STALE = "STALE"
STRUCTURAL_ONLY = "STRUCTURAL_ONLY"


def _canonical(value: object) -> str:
    """Normalise a tool result so two runs can be compared.

    Recorded results are strings (the Generator stores ``str(result)``), while a
    fresh call returns whatever the tool returns.  Comparing raw strings would
    make dict ordering significant, so anything that parses as JSON is compared
    as canonical JSON.
    """
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                return json.dumps(json.loads(stripped), sort_keys=True, ensure_ascii=False)
            except json.JSONDecodeError:
                pass
        return value
    try:
        return json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    except TypeError:  # pragma: no cover - default=str makes this unreachable
        return str(value)


@dataclass
class ReplayCall:
    """What happened when one recorded tool call was (or was not) re-run."""

    tool: str
    status: str  # replayed | skipped_side_effect | unavailable | unknown_tool | error
    matched: bool | None = None
    detail: str = ""


@dataclass
class ReplayStep:
    """One step of the replayed timeline."""

    step: int
    agent: str
    action: str
    sprint: int | None
    calls: list[ReplayCall] = field(default_factory=list)


class ReplayEngine:
    """Replays a recorded trace.  Read-only by construction."""

    def __init__(self, trace_data: dict, *, workspace_root: str | None = None) -> None:
        self.trace_data = trace_data if isinstance(trace_data, dict) else {}
        #: Where to look for the files the recorded calls referred to.  Without
        #: it, every call is reported as ``unavailable`` — the structural
        #: comparison still runs, because that needs no filesystem at all.
        self.workspace_root = workspace_root

    # -- reading the trace ------------------------------------------------

    def timeline(self) -> list[dict]:
        """The trace's steps, tolerating a legacy list-shaped ``trace_data``."""
        timeline = self.trace_data.get("timeline")
        if timeline is None and isinstance(self.trace_data, list):
            # Rows written before 2026-10-05 stored the raw Generator log as a
            # bare list.  They have no agent/action, so they are not replayable,
            # but reading them should not blow up.
            return []
        return [step for step in (timeline or []) if isinstance(step, dict)]

    def get_step(self, step_number: int) -> dict | None:
        """Get a specific step from the trace."""
        for step in self.timeline():
            if step.get("step") == step_number:
                return step
        return None

    def skeleton(self) -> list[tuple]:
        """The structural fingerprint this trace would be compared on."""
        from src.harness.observability.trace import trace_skeleton

        return trace_skeleton(self.trace_data)

    # -- re-execution -----------------------------------------------------

    def _resolve_args(self, args: dict) -> dict:
        """Rebase path arguments onto ``workspace_root`` where possible.

        The sprint workspace a trace was recorded in is a temp directory that is
        long gone by replay time, so recorded paths are rewritten onto a live
        root.  A path that cannot be rebased is left exactly as recorded: it may
        still exist (a trace can be recorded against a plain codebase path), and
        if it does not, the tool will say so — which is reported as
        ``unavailable`` rather than passing quietly.
        """
        resolved = dict(args)
        if not self.workspace_root:
            return resolved

        # A multi-root `allowed_workspace` is harness-injected by the
        # Generator loop (缺陷 20), not part of the model's recorded intent,
        # and its roots point at the sprint workspace that no longer exists.
        # Replaying with those stale roots would fail every read, so drop it
        # and let the rebased `path` speak for itself; secret/system
        # rejection in the tools still applies.
        if isinstance(resolved.get("allowed_workspace"), (list, tuple)):
            resolved.pop("allowed_workspace")

        for name in _PATH_ARG_NAMES:
            value = resolved.get(name)
            if not isinstance(value, str):
                continue
            rebased = rebase_workspace_path(value, self.workspace_root)
            if rebased is not None:
                resolved[name] = rebased
        return resolved

    async def _replay_call(self, call: dict) -> ReplayCall:
        from src.tools.registry import registry

        tool_name = str(call.get("tool", ""))
        annotation = TOOL_ANNOTATIONS.get(tool_name)

        if annotation is None:
            return ReplayCall(tool_name, "unknown_tool", detail="no entry in TOOL_ANNOTATIONS")

        if not annotation["readOnlyHint"]:
            return ReplayCall(
                tool_name,
                "skipped_side_effect",
                detail="not read-only — replay never mutates state",
            )

        if registry.get_tool(tool_name) is None:
            return ReplayCall(tool_name, "unknown_tool", detail="tool is not registered")

        args = self._resolve_args(call.get("args") or {})

        try:
            fresh = await registry.execute(tool_name, **args)
        except (FileNotFoundError, PermissionError, NotADirectoryError) as exc:
            # The artefact the call referred to is gone.  That is not a
            # divergence and not a pass — it is "could not check".
            return ReplayCall(tool_name, "unavailable", detail=f"{type(exc).__name__}: {exc}")
        except Exception as exc:
            return ReplayCall(tool_name, "error", detail=f"{type(exc).__name__}: {exc}")

        matched = _canonical(fresh) == _canonical(call.get("result", ""))
        return ReplayCall(
            tool_name,
            "replayed",
            matched=matched,
            detail="identical result" if matched else "result differs from the recording",
        )

    async def replay(self, *, max_calls: int = DEFAULT_MAX_CALLS) -> dict:
        """Replay the trace and report what matched.

        Returns a JSON-serialisable report; it never raises for a trace that is
        merely empty, legacy, or un-replayable.
        """
        steps: list[ReplayStep] = []
        counts = {"replayed": 0, "matched": 0, "mismatched": 0, "skipped": 0, "unavailable": 0, "errors": 0}
        executed = 0
        truncated = False

        for raw_step in self.timeline():
            step = ReplayStep(
                step=int(raw_step.get("step", len(steps) + 1)),
                agent=str(raw_step.get("agent", "")),
                action=str(raw_step.get("action", "")),
                sprint=raw_step.get("sprint"),
            )
            for raw_call in raw_step.get("tool_calls") or []:
                if not isinstance(raw_call, dict):
                    continue
                if executed >= max_calls:
                    truncated = True
                    break

                call = await self._replay_call(raw_call)
                if call.status == "replayed":
                    executed += 1
                    counts["replayed"] += 1
                    if call.matched:
                        counts["matched"] += 1
                    else:
                        counts["mismatched"] += 1
                elif call.status == "skipped_side_effect":
                    counts["skipped"] += 1
                elif call.status == "error":
                    counts["errors"] += 1
                else:
                    counts["unavailable"] += 1
                step.calls.append(call)
            steps.append(step)
            if truncated:
                break

        return {
            "trace_id": self.trace_data.get("trace_id", ""),
            "task_id": self.trace_data.get("task_id", ""),
            "steps_total": len(self.timeline()),
            "steps_replayed": len(steps),
            "consistency": counts,
            "verdict": self._verdict(counts),
            "truncated": truncated,
            "comparison_basis": "structural: (agent, action, sprint, tool names) per step",
            "steps": [asdict(step) for step in steps],
        }

    @staticmethod
    def _verdict(counts: dict) -> str:
        if counts["mismatched"]:
            return STALE
        if counts["replayed"] == 0:
            # Nothing could be re-run — that is a statement about the trace's
            # surroundings, not about consistency, and it must not read as a pass.
            return STRUCTURAL_ONLY
        if counts["unavailable"] or counts["errors"]:
            return CONSISTENT_PARTIAL
        return CONSISTENT


def compare_traces(reference: dict, candidate: dict) -> dict:
    """Structural diff between two traces.

    Used by the replay endpoint (a trace against itself after re-execution is
    trivially equal, so the interesting comparisons are between runs) and by the
    ablation experiment, where "did the harness change behaviour" is exactly this
    question.
    """
    from src.harness.observability.trace import trace_skeleton

    left, right = trace_skeleton(reference), trace_skeleton(candidate)

    def describe(entry: tuple) -> dict:
        agent, action, sprint, tools = entry
        return {"agent": agent, "action": action, "sprint": sprint, "tools": list(tools)}

    divergences = [
        {"step": index + 1, "reference": describe(a), "candidate": describe(b)}
        for index, (a, b) in enumerate(zip(left, right))
        if a != b
    ]
    return {
        "consistent": left == right,
        "reference_steps": len(left),
        "candidate_steps": len(right),
        "divergences": divergences[:50],
        "divergence_count": len(divergences) + abs(len(left) - len(right)),
    }
