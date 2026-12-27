"""Tests for the read boundary (缺陷 20).

Before this fix the write side was confined to the sprint workspace by
`pre_write_hook`, but `read_file` / `list_directory` / `search_code` had no
`allowed_workspace` parameter at all — they would read anywhere on the
filesystem. The Generator loop rejected out-of-workspace reads through
`guard_tool_call`, but the tools themselves enforced nothing, so any other
caller inherited no boundary. `search_marker` in the ablation harness even
called `search_code(..., allowed_workspace=...)` and would have raised
TypeError if anyone had called it.

These tests pin the mechanism at the tool layer, where the boundary now
lives, plus the Generator-side injection that feeds it model-proof roots.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import src.tools.code_ops  # noqa: F401  (registers search_code)
import src.tools.file_ops  # noqa: F401  (registers read tools)
from src.agents.generator import GeneratorAgent
from src.harness.ablation.measure import search_marker
from src.harness.context.disclosure import ProgressiveDisclosure
from src.harness.observability.replay import ReplayEngine
from src.harness.safety.hooks import pre_read_hook
from src.tools.code_ops import search_code
from src.tools.file_ops import list_directory, read_file


def _symlink(link: Path, target: Path) -> bool:
    try:
        link.symlink_to(target)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# pre_read_hook
# ---------------------------------------------------------------------------


def test_pre_read_hook_without_roots_still_rejects_secrets(tmp_path: Path):
    """Secret rejection applies even with no workspace given.

    A credential file is not a legitimate read target for any caller; this is
    the same promise `guard_tool_call` already made for the agent loop.
    """
    secret = tmp_path / ".env"
    secret.write_text("TOKEN=abc", encoding="utf-8")
    result = pre_read_hook(str(secret))
    assert result.exit_code == 2
    assert "secret" in result.reason.lower()


def test_pre_read_hook_accepts_multiple_roots(tmp_path: Path):
    """The Generator injects (sprint workspace, codebase) as two roots."""
    workspace = tmp_path / "ws"
    codebase = tmp_path / "cb"
    workspace.mkdir()
    codebase.mkdir()
    in_codebase = codebase / "a.py"
    in_codebase.write_text("x = 1", encoding="utf-8")
    assert pre_read_hook(str(in_codebase), (str(workspace), str(codebase))).exit_code == 0
    outside = tmp_path / "outside.py"
    outside.write_text("x = 1", encoding="utf-8")
    assert pre_read_hook(str(outside), (str(workspace), str(codebase))).exit_code == 2


# ---------------------------------------------------------------------------
# read_file
# ---------------------------------------------------------------------------


def test_read_file_inside_allowed_workspace(tmp_path: Path):
    target = tmp_path / "src" / "a.py"
    target.parent.mkdir()
    target.write_text("hello", encoding="utf-8")
    assert read_file(str(target), allowed_workspace=str(tmp_path)) == "hello"


def test_read_file_outside_allowed_workspace_rejected(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("secret-ish", encoding="utf-8")
    with pytest.raises(PermissionError):
        read_file(str(outside), allowed_workspace=str(workspace))


def test_read_file_traversal_rejected(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError):
        read_file(str(workspace / ".." / "outside.py"), allowed_workspace=str(workspace))


def test_read_file_secret_inside_workspace_rejected(tmp_path: Path):
    """Being inside the workspace does not make a credential readable."""
    secret = tmp_path / "id_rsa"
    secret.write_text("PRIVATE", encoding="utf-8")
    with pytest.raises(PermissionError, match="secret"):
        read_file(str(secret), allowed_workspace=str(tmp_path))


def test_read_file_legacy_call_without_workspace_still_works(tmp_path: Path):
    """Trusted internal callers (replay, conventions reads) pass a root, but
    plain direct calls keep their old behaviour for ordinary files."""
    target = tmp_path / "a.py"
    target.write_text("legacy", encoding="utf-8")
    assert read_file(str(target)) == "legacy"


def test_read_file_symlink_escape_rejected(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("outside-marker", encoding="utf-8")
    if not _symlink(workspace / "linked.py", outside):
        pytest.skip("cannot create symlinks on this platform")
    with pytest.raises(PermissionError):
        read_file(str(workspace / "linked.py"), allowed_workspace=str(workspace))


# ---------------------------------------------------------------------------
# list_directory / search_code
# ---------------------------------------------------------------------------


def test_list_directory_outside_workspace_rejected(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(PermissionError):
        list_directory(str(tmp_path), allowed_workspace=str(workspace))


def test_list_directory_skips_symlink_escape_and_secrets(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "visible.py").write_text("x = 1", encoding="utf-8")
    (workspace / "id_rsa").write_text("PRIVATE", encoding="utf-8")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "hidden.py").write_text("x = 2", encoding="utf-8")
    if not _symlink(workspace / "linked_dir", outside_dir):
        pytest.skip("cannot create symlinks on this platform")

    listing = list_directory(str(workspace), allowed_workspace=str(workspace))
    assert "visible.py" in listing
    assert "id_rsa" not in listing
    assert "hidden.py" not in listing


def test_search_code_outside_workspace_rejected(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("MARKER = 1\n", encoding="utf-8")
    with pytest.raises(PermissionError):
        search_code(str(outside), "MARKER", allowed_workspace=str(workspace))


def test_search_code_skips_secret_files_and_symlink_escapes(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "visible.py").write_text("MARKER = 1\n", encoding="utf-8")
    (workspace / "key.pem").write_text("MARKER = secret\n", encoding="utf-8")
    outside = tmp_path / "outside.py"
    outside.write_text("MARKER = outside\n", encoding="utf-8")
    linked = _symlink(workspace / "linked.py", outside)
    if not linked:
        pytest.skip("cannot create symlinks on this platform")

    result = search_code(
        str(workspace), "MARKER", file_glob="*", allowed_workspace=str(workspace)
    )
    assert "visible.py" in result
    assert "secret" not in result
    assert "outside" not in result


def test_evaluator_and_diff_exclude_links_and_private_files(tmp_path: Path):
    from src.agents.generator import _iter_text_files
    from src.harness.evaluation.fresh_context import build_state_digest

    work = tmp_path / "work"
    private = work / "src" / ".ssh"
    private.mkdir(parents=True)
    (private / "data.py").write_text("private body")
    (work / "src" / "ok.py").write_text("visible = True")
    (work / "src" / "credentials.json").write_text("private body")
    assert "private body" not in str(_iter_text_files(str(work)))
    assert "private body" not in build_state_digest(str(work), 4000)
    assert "visible = True" in build_state_digest(str(work), 4000)
    external = tmp_path / "elsewhere.py"
    external.write_text("external body")
    try:
        (work / "src" / "link.py").symlink_to(external)
    except OSError:
        pytest.skip("cannot create symlinks on this platform")
    assert "external body" not in str(_iter_text_files(str(work)))
    assert "external body" not in build_state_digest(str(work), 4000)


def test_search_marker_passthrough_works(tmp_path: Path):
    """Regression: search_marker already passed allowed_workspace= to a
    signature that did not accept it (and declared a list return type for a
    string result). Calling it would have raised TypeError."""
    (tmp_path / "a.py").write_text("MARKER = 1\n", encoding="utf-8")
    result = search_marker(str(tmp_path), "MARKER")
    assert isinstance(result, str)
    assert "a.py" in result


# ---------------------------------------------------------------------------
# Generator injection + disclosure + replay
# ---------------------------------------------------------------------------


def test_generator_confine_overrides_model_supplied_roots():
    """The boundary roots are harness-owned: a model-supplied
    allowed_workspace='/' must not widen them."""
    args = {"path": "/ws/a.py", "allowed_workspace": "/"}
    GeneratorAgent._confine_tool_args("read_file", args, "/ws", "/cb")
    assert args["allowed_workspace"] == ("/ws", "/cb")

    write_args = {"path": "/ws/a.py", "content": "x"}
    GeneratorAgent._confine_tool_args("write_file", write_args, "/ws", "/cb")
    assert "allowed_workspace" not in write_args

    for tool in ("run_tests", "run_lint"):
        args = {"path": "/ws", "allowed_workspace": "/"}
        GeneratorAgent._confine_tool_args(tool, args, "/ws", "/cb")
        assert args["allowed_workspace"] == "/ws"


def test_disclosure_read_entry_point_cannot_escape_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.txt").write_text("outside", encoding="utf-8")
    disclosure = ProgressiveDisclosure(str(repo))
    assert disclosure.read_entry_point("../outside.txt") == "Access denied: ../outside.txt"


def test_replay_drops_harness_injected_allowed_workspace(tmp_path: Path):
    """Recorded traces carry the Generator-injected roots tuple; replaying
    with those stale roots would fail every read, so _resolve_args drops it
    while still rebasing the path onto the live workspace."""
    live_root = tmp_path / "live"
    engine = ReplayEngine({}, workspace_root=str(live_root))
    recorded = (
        "/tmp/agentforge_sprint_12345678-1234-5678-1234-567812345678_1/src/a.py"
    )
    resolved = engine._resolve_args(
        {"path": recorded, "allowed_workspace": ["/gone/ws", "/gone/cb"]}
    )
    assert "allowed_workspace" not in resolved
    assert resolved["path"] == str(live_root / "src" / "a.py")
