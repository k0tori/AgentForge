"""Tests for tool-path resolution (缺陷 19).

Background
----------
Measured on 2026-10-05 across two real runs: the Generator spent **61% of its
path-bearing tool calls on the original codebase** rather than the sprint
workspace it was supposed to be editing (187 of 305 calls in one run, 156 of 262
in the other).  It was reading a copy it cannot change.

The cause was not the model confusing two paths — it was the harness telling it
to.  ``GENERATOR_USER_PROMPT`` carried concrete examples:

    - Use read_file("{codebase_path}/src/models/note.py") to see the model pattern

So the fix has two halves, and both are pinned here:

* the prompt no longer points at the original (source fix);
* an absolute path into the original is remapped into the workspace (so a model
  that still does it gets the right file rather than a wasted round-trip).
"""

from __future__ import annotations

import pytest

from src.agents.generator import GeneratorAgent
from src.agents.prompts.generator import GENERATOR_SYSTEM_PROMPT, GENERATOR_USER_PROMPT
from src.harness.workspace import remap_into_sprint

CODEBASE = "/tmp/af-x/clean-toy"
WORKSPACE = "/tmp/agentforge_sprint_1293f4e6_1"


def _norm(path: str) -> str:
    """Compare paths separator-insensitively: the product joins with the
    host separator, so a POSIX-shaped expectation is wrong on Windows."""
    return path.replace("\\", "/")


# ---------------------------------------------------------------------------
# remap_into_sprint
# ---------------------------------------------------------------------------


def test_a_path_under_the_codebase_is_remapped():
    assert _norm(
        remap_into_sprint(f"{CODEBASE}/src/models/tag.py", CODEBASE, WORKSPACE)
    ) == f"{WORKSPACE}/src/models/tag.py"


def test_the_codebase_root_itself_maps_to_the_workspace_root():
    assert remap_into_sprint(CODEBASE, CODEBASE, WORKSPACE) == WORKSPACE


def test_a_path_outside_the_codebase_is_left_alone():
    """Returning None means "not mine to touch" — the caller must not guess."""
    assert remap_into_sprint("/etc/passwd", CODEBASE, WORKSPACE) is None
    assert remap_into_sprint("/tmp/other/file.py", CODEBASE, WORKSPACE) is None


def test_a_sibling_with_a_shared_prefix_is_not_remapped():
    """`/tmp/af-x/clean-toy-2` is not inside `/tmp/af-x/clean-toy`."""
    assert remap_into_sprint(f"{CODEBASE}-2/src/x.py", CODEBASE, WORKSPACE) is None


@pytest.mark.parametrize(("codebase", "workspace"), [("", WORKSPACE), (CODEBASE, "")])
def test_remap_needs_both_roots(codebase: str, workspace: str):
    assert remap_into_sprint(f"{CODEBASE}/src/x.py", codebase, workspace) is None


def test_windows_separators_are_handled():
    assert _norm(
        remap_into_sprint(r"C:\work\repo\src\models\tag.py", r"C:\work\repo", WORKSPACE)
    ) == f"{WORKSPACE}/src/models/tag.py"


# ---------------------------------------------------------------------------
# _resolve_tool_paths
# ---------------------------------------------------------------------------


def test_relative_paths_resolve_against_the_workspace():
    args = {"path": "src/models/tag.py"}

    GeneratorAgent._resolve_tool_paths(args, WORKSPACE, CODEBASE)

    assert _norm(args["path"]) == f"{WORKSPACE}/src/models/tag.py"


def test_absolute_paths_into_the_codebase_are_remapped():
    """The case that was silently passing through before."""
    args = {"path": f"{CODEBASE}/src/models/note.py"}

    GeneratorAgent._resolve_tool_paths(args, WORKSPACE, CODEBASE)

    assert _norm(args["path"]) == f"{WORKSPACE}/src/models/note.py"


def test_absolute_paths_elsewhere_are_left_untouched():
    args = {"path": "/etc/hosts"}

    GeneratorAgent._resolve_tool_paths(args, WORKSPACE, CODEBASE)

    assert _norm(args["path"]) == "/etc/hosts"


def test_args_without_a_path_are_untouched():
    args = {"pattern": "def main"}

    GeneratorAgent._resolve_tool_paths(args, WORKSPACE, CODEBASE)

    assert args == {"pattern": "def main"}


@pytest.mark.parametrize("value", [None, "", 42])
def test_a_missing_or_non_string_path_is_ignored(value):
    args = {"path": value}

    GeneratorAgent._resolve_tool_paths(args, WORKSPACE, CODEBASE)

    assert args["path"] == value


def test_codebase_path_defaults_to_empty_so_remapping_is_opt_in():
    """Callers that do not pass it must still get the relative-path behaviour."""
    args = {"path": "src/x.py"}

    GeneratorAgent._resolve_tool_paths(args, WORKSPACE)

    assert _norm(args["path"]) == f"{WORKSPACE}/src/x.py"


# ---------------------------------------------------------------------------
# The prompt — the actual root cause
# ---------------------------------------------------------------------------


def test_the_user_prompt_no_longer_names_the_original_codebase():
    """This is the source fix. Without it the remap only treats the symptom."""
    assert "{codebase_path}" not in GENERATOR_USER_PROMPT
    assert "{sprint_workspace}" in GENERATOR_USER_PROMPT


def test_the_rendered_user_prompt_only_mentions_the_workspace():
    rendered = GENERATOR_USER_PROMPT.format(
        sprint_number=1, sprint_goal="add a Tag resource", sprint_workspace=WORKSPACE
    )

    assert WORKSPACE in rendered
    assert "read_file(\"" in rendered  # the examples survive
    assert "/tmp/af-x/clean-toy" not in rendered


def test_the_system_prompt_forbids_leaving_the_workspace():
    rendered = GENERATOR_SYSTEM_PROMPT.format(
        sprint_workspace=WORKSPACE,
        sprint_contract="[]",
        conventions="# Conventions",
        eval_feedback_section="",
    )

    assert f"Never read or write outside {WORKSPACE}" in rendered


def test_the_system_prompt_explains_why_the_original_looks_wrong():
    """Without the reason, "don't read it" is just a rule to be ignored."""
    rendered = GENERATOR_SYSTEM_PROMPT.format(
        sprint_workspace=WORKSPACE,
        sprint_contract="[]",
        conventions="# Conventions",
        eval_feedback_section="",
    )

    assert "pre-task snapshot" in rendered
    assert "does not contain your changes" in rendered


def test_both_prompts_still_format_without_error():
    """A stray brace in a prompt template is a runtime crash, not a typo."""
    GENERATOR_SYSTEM_PROMPT.format(
        sprint_workspace=WORKSPACE, sprint_contract="[]", conventions="", eval_feedback_section=""
    )
    GENERATOR_USER_PROMPT.format(sprint_number=1, sprint_goal="x", sprint_workspace=WORKSPACE)
