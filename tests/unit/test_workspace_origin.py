"""Tests for the task-origin snapshot and rollback (缺陷 16).

Background (docs/gap-closure-plan-2026-10-04.md 缺陷 16):

Earlier sprints merge into the codebase as checkpoints.  When the Generator then
stalls and the task is re-planned, `current_sprint` goes back to 1 — but the
codebase still contains every merged sprint.  Re-running Sprint 1 against an
already-completed codebase produces empty diffs and therefore no evidence, so
Default-FAIL blocks every criterion.

The fix: snapshot the codebase before the first merge, and roll it back on
replan, so "start over" actually starts over.
"""

from __future__ import annotations

import shutil
import tempfile
import uuid
from pathlib import Path

import pytest

from src.harness.workspace import SprintWorkspace


@pytest.fixture(autouse=True)
def _clean_origin_snapshots():
    """Origin snapshots live in the system temp dir; don't leak them between runs."""
    pattern = "agentforge_origin_test-*"
    before = set(Path(tempfile.gettempdir()).glob(pattern))
    yield
    for path in set(Path(tempfile.gettempdir()).glob(pattern)) - before:
        shutil.rmtree(path, ignore_errors=True)


def _make_codebase(root: Path) -> Path:
    (root / "src" / "pkg").mkdir(parents=True)
    (root / "src" / "pkg" / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "README.md").write_text("hello\n", encoding="utf-8")
    # ignored paths must never be touched by snapshot or rollback
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    return root


def _ws(codebase: Path) -> SprintWorkspace:
    return SprintWorkspace(str(codebase), f"test-{uuid.uuid4()}", 1)


def test_origin_snapshot_is_taken_once(tmp_path: Path):
    """A second call must not overwrite the origin with post-merge state."""
    codebase = _make_codebase(tmp_path / "toy")
    ws = _ws(codebase)

    ws.ensure_origin_snapshot()
    (codebase / "src" / "pkg" / "keep.py").write_text("VALUE = 999\n", encoding="utf-8")
    ws.ensure_origin_snapshot()  # no-op

    origin_copy = (ws.origin_path() / "src" / "pkg" / "keep.py").read_text(encoding="utf-8")
    assert origin_copy == "VALUE = 1\n"


def test_restore_removes_files_added_after_the_snapshot(tmp_path: Path):
    codebase = _make_codebase(tmp_path / "toy")
    ws = _ws(codebase)
    ws.ensure_origin_snapshot()

    (codebase / "src" / "pkg" / "added.py").write_text("NEW = True\n", encoding="utf-8")
    (codebase / "src" / "extra").mkdir()
    (codebase / "src" / "extra" / "nested.py").write_text("X = 1\n", encoding="utf-8")

    assert ws.restore_origin() is True

    assert not (codebase / "src" / "pkg" / "added.py").exists()
    assert not (codebase / "src" / "extra").exists(), "now-empty directories must be cleaned up"


def test_restore_reverts_modified_files(tmp_path: Path):
    codebase = _make_codebase(tmp_path / "toy")
    ws = _ws(codebase)
    ws.ensure_origin_snapshot()

    (codebase / "src" / "pkg" / "keep.py").write_text("VALUE = 42\n", encoding="utf-8")
    (codebase / "README.md").write_text("rewritten\n", encoding="utf-8")

    assert ws.restore_origin() is True

    assert (codebase / "src" / "pkg" / "keep.py").read_text(encoding="utf-8") == "VALUE = 1\n"
    assert (codebase / "README.md").read_text(encoding="utf-8") == "hello\n"


def test_restore_never_touches_ignored_paths(tmp_path: Path):
    """Deleting files that are missing from the snapshot must not reach .git."""
    codebase = _make_codebase(tmp_path / "toy")
    ws = _ws(codebase)
    ws.ensure_origin_snapshot()

    # something the Generator would never touch, created after the snapshot
    (codebase / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (codebase / "src" / "pkg" / "__pycache__").mkdir()
    (codebase / "src" / "pkg" / "__pycache__" / "keep.cpython-312.pyc").write_bytes(b"\x00")

    ws.restore_origin()

    assert (codebase / ".git" / "config").exists()
    assert (codebase / ".git" / "HEAD").exists(), ".git contents must survive a rollback"


def test_restore_reports_failure_without_a_snapshot(tmp_path: Path):
    """No snapshot means no rollback — the caller must not assume a clean state."""
    codebase = _make_codebase(tmp_path / "toy")
    ws = _ws(codebase)

    assert ws.restore_origin() is False


def test_restore_is_idempotent(tmp_path: Path):
    codebase = _make_codebase(tmp_path / "toy")
    ws = _ws(codebase)
    ws.ensure_origin_snapshot()
    (codebase / "src" / "pkg" / "added.py").write_text("X = 1\n", encoding="utf-8")

    ws.restore_origin()
    ws.restore_origin()

    assert not (codebase / "src" / "pkg" / "added.py").exists()
    assert (codebase / "src" / "pkg" / "keep.py").read_text(encoding="utf-8") == "VALUE = 1\n"
