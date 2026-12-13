"""Tests for replay (design doc 6.2).

Two things are being pinned here:

* the **comparison basis** — ``(agent, action, sprint, tool names)`` per step,
  and nothing else.  An LLM is not deterministic, so comparing ``thought`` or
  ``result`` would make replay fail every time, which is the same as not having
  it.
* the **safety property** — replay re-executes read-only tools and *nothing
  else*.  A replay that quietly ran ``write_file`` would be a replay that
  silently rewrote the codebase.
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

import src.tools.file_ops  # noqa: F401  (registers the tools under test)
from src.harness.observability.replay import (
    CONSISTENT,
    CONSISTENT_PARTIAL,
    STALE,
    STRUCTURAL_ONLY,
    ReplayEngine,
    compare_traces,
)
from src.harness.observability.trace import trace_skeleton
from src.harness.workspace import rebase_workspace_path


def _trace(*steps: dict) -> dict:
    return {"trace_id": "t-1", "task_id": "task-1", "timeline": list(steps), "summary": {}}


def _step(number: int, calls: list[dict], *, agent: str = "generator", action: str = "generate", sprint: int = 1):
    return {"step": number, "agent": agent, "action": action, "sprint": sprint, "tool_calls": calls}


# ---------------------------------------------------------------------------
# The comparison basis
# ---------------------------------------------------------------------------


def test_skeleton_reduces_a_trace_to_its_structure():
    trace = _trace(
        _step(1, [{"tool": "read_file"}, {"tool": "write_file"}]),
        _step(2, [], agent="evaluator", action="evaluate"),
    )

    assert trace_skeleton(trace) == [
        ("generator", "generate", 1, ("read_file", "write_file")),
        ("evaluator", "evaluate", 1, ()),
    ]


def test_skeleton_ignores_thoughts_and_results():
    """The whole point: non-deterministic text must not affect the comparison."""
    left = _trace(_step(1, [{"tool": "read_file", "args": {"path": "a"}, "result": "AAA"}]))
    right = _trace(_step(1, [{"tool": "read_file", "args": {"path": "a"}, "result": "BBB"}]))

    assert trace_skeleton(left) == trace_skeleton(right)


def test_skeleton_of_a_legacy_list_trace_is_empty():
    """Rows written before 2026-10-05 are bare lists with no agent/action."""
    assert trace_skeleton([{"tool_name": "read_file"}]) == []  # type: ignore[arg-type]


def test_compare_traces_reports_the_first_divergence():
    reference = _trace(_step(1, [{"tool": "read_file"}]), _step(2, []))
    candidate = _trace(_step(1, [{"tool": "list_directory"}]), _step(2, []))

    result = compare_traces(reference, candidate)

    assert result["consistent"] is False
    assert result["divergence_count"] == 1
    assert result["divergences"][0]["step"] == 1
    assert result["divergences"][0]["reference"]["tools"] == ["read_file"]
    assert result["divergences"][0]["candidate"]["tools"] == ["list_directory"]


def test_compare_traces_counts_a_length_difference():
    reference = _trace(_step(1, []), _step(2, []))
    candidate = _trace(_step(1, []))

    result = compare_traces(reference, candidate)

    assert result["consistent"] is False
    assert result["divergence_count"] == 1


def test_compare_traces_accepts_identical_skeletons():
    trace = _trace(_step(1, [{"tool": "read_file"}]))

    assert compare_traces(trace, trace)["consistent"] is True


# ---------------------------------------------------------------------------
# Read-only re-execution
# ---------------------------------------------------------------------------


async def test_read_only_call_is_replayed_and_matched(tmp_path: Path):
    target = tmp_path / "note.py"
    target.write_text("hello", encoding="utf-8")

    report = await ReplayEngine(
        _trace(_step(1, [{"tool": "read_file", "args": {"path": str(target)}, "result": "hello"}]))
    ).replay()

    assert report["consistency"]["replayed"] == 1
    assert report["consistency"]["matched"] == 1
    assert report["verdict"] == CONSISTENT


async def test_a_changed_artefact_is_reported_as_stale(tmp_path: Path):
    target = tmp_path / "note.py"
    target.write_text("changed since the recording", encoding="utf-8")

    report = await ReplayEngine(
        _trace(_step(1, [{"tool": "read_file", "args": {"path": str(target)}, "result": "hello"}]))
    ).replay()

    assert report["consistency"]["mismatched"] == 1
    assert report["verdict"] == STALE


async def test_write_tools_are_never_executed(tmp_path: Path):
    """The safety property. A replay that wrote files would be a disaster."""
    target = tmp_path / "should_not_exist.py"

    report = await ReplayEngine(
        _trace(
            _step(
                1,
                [{"tool": "write_file", "args": {"path": str(target), "content": "boom"}, "result": "ok"}],
            )
        )
    ).replay()

    assert report["consistency"]["skipped"] == 1
    assert report["consistency"]["replayed"] == 0
    assert not target.exists()


async def test_missing_artefact_is_unavailable_not_a_pass(tmp_path: Path):
    """'We could not check' must not look like 'this checked out'."""
    report = await ReplayEngine(
        _trace(_step(1, [{"tool": "read_file", "args": {"path": str(tmp_path / "gone.py")}, "result": "x"}]))
    ).replay()

    assert report["consistency"]["unavailable"] == 1
    assert report["consistency"]["replayed"] == 0
    assert report["verdict"] == STRUCTURAL_ONLY


async def test_partial_replay_is_not_reported_as_fully_consistent(tmp_path: Path):
    present = tmp_path / "here.py"
    present.write_text("ok", encoding="utf-8")

    report = await ReplayEngine(
        _trace(
            _step(
                1,
                [
                    {"tool": "read_file", "args": {"path": str(present)}, "result": "ok"},
                    {"tool": "read_file", "args": {"path": str(tmp_path / "gone.py")}, "result": "x"},
                ],
            )
        )
    ).replay()

    assert report["verdict"] == CONSISTENT_PARTIAL
    assert report["consistency"] == {
        "replayed": 1,
        "matched": 1,
        "mismatched": 0,
        "skipped": 0,
        "unavailable": 1,
        "errors": 0,
    }


async def test_unannotated_tool_is_reported_rather_than_assumed_safe():
    report = await ReplayEngine(_trace(_step(1, [{"tool": "mystery_tool", "args": {}}]))).replay()

    assert report["steps"][0]["calls"][0]["status"] == "unknown_tool"
    assert report["verdict"] == STRUCTURAL_ONLY


async def test_max_calls_truncates_and_says_so(tmp_path: Path):
    target = tmp_path / "note.py"
    target.write_text("x", encoding="utf-8")
    calls = [{"tool": "read_file", "args": {"path": str(target)}, "result": "x"} for _ in range(5)]

    report = await ReplayEngine(_trace(_step(1, calls))).replay(max_calls=2)

    assert report["truncated"] is True
    assert report["consistency"]["replayed"] == 2


async def test_legacy_list_trace_replays_to_nothing_without_crashing():
    report = await ReplayEngine([{"tool_name": "read_file"}]).replay()  # type: ignore[arg-type]

    assert report["steps_total"] == 0
    assert report["verdict"] == STRUCTURAL_ONLY


# ---------------------------------------------------------------------------
# Rebasing recorded sprint-workspace paths
# ---------------------------------------------------------------------------


def test_rebase_rewrites_a_sprint_workspace_path():
    task_id = uuid.uuid4()
    recorded = f"/tmp/agentforge_sprint_{task_id}_2/src/models/tag.py"

    # Separator-insensitive: the product joins with the host separator.
    assert rebase_workspace_path(recorded, "/live/root").replace("\\", "/") == "/live/root/src/models/tag.py"


def test_rebase_returns_none_for_a_path_outside_a_workspace():
    """Better to admit ignorance than to guess at a path."""
    assert rebase_workspace_path("/somewhere/else/file.py", "/live/root") is None


async def test_replay_rebases_paths_onto_a_live_workspace(tmp_path: Path):
    """A recorded temp path must be translated, or replay is useless in practice.

    The sprint workspace a trace was recorded in no longer exists, so the
    absolute path in the recording points at nothing.
    """
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "note.py").write_text("hello", encoding="utf-8")

    recorded = f"/tmp/agentforge_sprint_{uuid.uuid4()}_1/src/note.py"
    report = await ReplayEngine(
        _trace(_step(1, [{"tool": "read_file", "args": {"path": recorded}, "result": "hello"}])),
        workspace_root=str(tmp_path),
    ).replay()

    assert report["consistency"]["matched"] == 1
    assert report["verdict"] == CONSISTENT


@pytest.mark.parametrize("status", ["replayed", "skipped_side_effect", "unavailable", "unknown_tool"])
async def test_every_call_gets_a_status(status: str):
    """No call may be silently dropped from the report."""
    calls = {
        "replayed": {"tool": "read_file", "args": {"path": "/definitely/gone"}, "result": ""},
        "skipped_side_effect": {"tool": "write_file", "args": {}, "result": ""},
        "unavailable": {"tool": "read_file", "args": {"path": "/definitely/gone"}, "result": ""},
        "unknown_tool": {"tool": "nope", "args": {}},
    }
    report = await ReplayEngine(_trace(_step(1, [calls[status]]))).replay()

    reported = report["steps"][0]["calls"][0]["status"]
    if status == "replayed":
        # A missing file makes it unavailable; either way it must be reported.
        assert reported in ("replayed", "unavailable")
    else:
        assert reported == status
