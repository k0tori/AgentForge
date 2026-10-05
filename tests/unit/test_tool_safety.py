"""Tests for Rule of Two enforcement and for the tool-annotation table.

Two properties are under test, and both are about *mechanism* rather than intent:

1. Rule of Two actually blocks something.  Before 2026-10-05
   ``validate_tool_set()`` existed but no code path called it (缺陷 8) — the
   constraint was a comment with a function attached.  These tests pin the fact
   that registering a violating tool now raises.

2. There is exactly **one** source of truth for annotations.  They used to be
   passed in by each tool module while ``TOOL_ANNOTATIONS`` kept a second copy,
   and Rule of Two validated against the copy.  The last test here measures the
   annotations against the tools' real behaviour, because a safety input that
   drifts from reality is worse than no input at all.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

# Importing the tool modules is what registers them.
import src.tools.code_ops  # noqa: F401
import src.tools.file_ops  # noqa: F401
import src.tools.retrieval_ops  # noqa: F401
import src.tools.test_ops  # noqa: F401
from src.harness.safety.annotations import TOOL_ANNOTATIONS
from src.harness.safety.rule_of_two import (
    RuleOfTwoError,
    audit_tool_names,
    validate_tool_set,
)
from src.tools.registry import ToolRegistry, registry


def _annotation(**overrides) -> dict[str, bool]:
    base = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# The single source of truth
# ---------------------------------------------------------------------------


def test_registry_takes_annotations_from_the_shared_table():
    """Every registered tool's annotations must equal its ``TOOL_ANNOTATIONS`` entry."""
    assert registry.get_tool_names(), "expected the production tools to be registered"

    for tool in registry.get_all_tools():
        assert tool.annotations == dict(TOOL_ANNOTATIONS[tool.name]), (
            f"{tool.name} carries annotations that differ from the shared table"
        )


def test_register_has_no_annotations_parameter():
    """The parameter is gone on purpose — that is what removed the second copy.

    If someone adds it back, the drift becomes possible again, so this fails
    loudly rather than letting the two copies quietly diverge.
    """
    import inspect

    params = inspect.signature(ToolRegistry.register).parameters
    assert "annotations" not in params


def test_every_registered_tool_is_annotated():
    unannotated = [name for name in registry.get_tool_names() if name not in TOOL_ANNOTATIONS]
    assert unannotated == []


# ---------------------------------------------------------------------------
# Enforcement
# ---------------------------------------------------------------------------


def test_unannotated_tool_cannot_be_registered():
    """Silence must not look like safety: an unevaluable tool is refused."""
    fresh = ToolRegistry()

    with pytest.raises(RuleOfTwoError, match="TOOL_ANNOTATIONS"):
        fresh.register(name="definitely_not_annotated", func=lambda: None, description="x")

    assert fresh.get_tool("definitely_not_annotated") is None


def test_openworld_write_tool_cannot_be_registered(monkeypatch):
    """The Rule of Two case itself: network egress + write capability in one tool."""
    monkeypatch.setitem(
        TOOL_ANNOTATIONS,
        "fetch_and_overwrite",
        _annotation(readOnlyHint=False, destructiveHint=True, openWorldHint=True),
    )
    fresh = ToolRegistry()

    with pytest.raises(RuleOfTwoError, match="Rule of Two"):
        fresh.register(name="fetch_and_overwrite", func=lambda: None, description="x")

    assert fresh.get_tool("fetch_and_overwrite") is None


def test_network_tool_that_is_read_only_still_registers(monkeypatch, caplog):
    """The name heuristic is advisory. A guess must not block a safe tool.

    ``fetch_notes`` with ``openWorldHint=false`` does not reach the network, so
    it is not a Rule of Two violation — but its name is worth a warning.
    """
    monkeypatch.setitem(TOOL_ANNOTATIONS, "fetch_notes", _annotation())
    fresh = ToolRegistry()

    with caplog.at_level(logging.WARNING):
        fresh.register(name="fetch_notes", func=lambda: None, description="x")

    assert fresh.get_tool("fetch_notes") is not None
    assert any("network capability" in record.getMessage() for record in caplog.records)


def test_production_tool_set_satisfies_rule_of_two():
    """The real tool set must pass the check that registration enforces."""
    assert validate_tool_set(registry.get_tool_names()) == []


# ---------------------------------------------------------------------------
# The validator itself
# ---------------------------------------------------------------------------


def test_validate_reports_missing_annotations_as_a_violation():
    assert validate_tool_set(["nope_not_here"]) == [
        "Tool 'nope_not_here' has no entry in TOOL_ANNOTATIONS — Rule of Two cannot be "
        "evaluated for an unannotated tool"
    ]


def test_validate_accepts_the_write_tool_that_never_reaches_the_network():
    """write_file is destructive but openWorld=false, so it is allowed."""
    assert validate_tool_set(["write_file"]) == []


def test_audit_is_separate_from_validation(monkeypatch):
    """A suspicious name produces a warning, and *not* a violation.

    Conflating the two was the latent bug: once registration refused violations,
    a name heuristic would have blocked safe tools.
    """
    monkeypatch.setitem(TOOL_ANNOTATIONS, "socket_probe", _annotation())

    assert validate_tool_set(["socket_probe"]) == []
    assert len(audit_tool_names(["socket_probe"])) == 1
    assert audit_tool_names(["read_file"]) == []


# ---------------------------------------------------------------------------
# Annotations must match measured behaviour
# ---------------------------------------------------------------------------


def _snapshot(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*")}


def test_read_only_annotations_match_measured_behaviour(tmp_path: Path):
    """`readOnlyHint` is a claim about behaviour — so check it against behaviour.

    It is not decoration: Rule of Two is decided from it, so a wrong value either
    lets an unsafe tool through or blocks a safe one.  缺陷 7 asserted that both
    ``run_tests`` and ``run_lint`` "不修改文件"; measuring shows that is true only
    for ``run_lint``.
    """
    from src.tools.test_ops import run_lint, run_tests

    (tmp_path / "test_probe.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")

    before = _snapshot(tmp_path)
    run_lint(str(tmp_path), allowed_workspace=str(tmp_path))
    lint_created = _snapshot(tmp_path) - before

    before = _snapshot(tmp_path)
    run_tests(str(tmp_path), allowed_workspace=str(tmp_path))
    tests_created = _snapshot(tmp_path) - before

    assert (lint_created == set()) is TOOL_ANNOTATIONS["run_lint"]["readOnlyHint"], (
        f"run_lint created {sorted(lint_created)} but is annotated "
        f"readOnlyHint={TOOL_ANNOTATIONS['run_lint']['readOnlyHint']}"
    )
    assert (tests_created == set()) is TOOL_ANNOTATIONS["run_tests"]["readOnlyHint"], (
        f"run_tests created {sorted(tests_created)} but is annotated "
        f"readOnlyHint={TOOL_ANNOTATIONS['run_tests']['readOnlyHint']}"
    )
