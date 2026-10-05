"""Sprint workspace lifecycle management.

Provides isolated, seeded working directories for each Sprint,
with merge-on-pass and discard-on-fail semantics.

This replaces the previous approach where Generator created an empty
tempdir (no seed) and Evaluator tested the original codebase_path
(not the Sprint workspace), making computational sensors meaningless.
"""

from __future__ import annotations

import logging
import re
import shutil
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

# Names never seeded, merged, or deleted by this module.
IGNORED_NAMES = frozenset(
    {".git", "__pycache__", ".pytest_cache", "node_modules", ".ruff_cache", ".mypy_cache"}
)
IGNORED_SUFFIXES = (".pyc",)

# Patterns excluded when seeding or merging the workspace
IGNORE_PATTERNS = shutil.ignore_patterns(*IGNORED_NAMES, "*.pyc")

ORIGIN_PREFIX = "agentforge_origin_"
SPRINT_PREFIX = "agentforge_sprint_"

#: Recognises the leaf directory of a sprint workspace inside an absolute path.
#: The recorded tool-call arguments in a trace point at these temp directories,
#: and replay needs to rebase them onto a live workspace.  Keeping the pattern
#: here means the naming convention lives in exactly one place.
SPRINT_WORKSPACE_DIR = re.compile(rf"{SPRINT_PREFIX}(?P<task_id>[0-9a-fA-F-]+)_(?P<sprint>\d+)")


def is_ignored(rel: Path) -> bool:
    """True if any part of a workspace-relative path is excluded from management."""
    if any(part in IGNORED_NAMES for part in rel.parts):
        return True
    return rel.name.endswith(IGNORED_SUFFIXES)


def rebase_workspace_path(path: str, new_root: str) -> str | None:
    """Rewrite a recorded sprint-workspace path to live under ``new_root``.

    Replay re-runs recorded tool calls, but the sprint workspace they ran in is
    a temp directory that is gone by the time anyone replays the trace.  The
    harness owns the naming (``agentforge_sprint_<task>_<n>``), so it is also the
    right place to undo it.

    Returns ``None`` when the path was never inside a sprint workspace — the
    caller should then treat it as unavailable rather than guess.
    """
    normalized = path.replace("\\", "/")
    match = SPRINT_WORKSPACE_DIR.search(normalized)
    if match is None:
        return None
    suffix = normalized[match.end() :].lstrip("/")
    return str(Path(new_root) / suffix) if suffix else str(new_root)


def remap_into_sprint(path: str, codebase_path: str, sprint_workspace: str) -> str | None:
    """Rewrite a path under the original codebase to its sprint-workspace twin.

    The Generator is handed **both** paths — the sprint workspace it must edit
    and the codebase the task started from.  Measured on 2026-10-05, it spent
    the *majority* of its file reads on the original: 187 of 305 path-bearing
    calls in one real run, 156 of 262 in another (61% both times).  It was
    reading a copy it cannot change, which burns the iteration and token budget
    and shows it the pre-sprint state — so it could conclude that something it
    had just written was missing.

    The sprint workspace is seeded as a complete copy, so the model's intent
    ("read ``src/models/tag.py``") is served correctly by the workspace file.
    Remapping serves that intent; refusing would cost a round-trip to teach a
    lesson the prompt should not have created.

    Returns ``None`` when ``path`` is not under ``codebase_path`` — the caller
    then leaves it alone rather than guessing.
    """
    if not codebase_path or not sprint_workspace:
        return None

    normalized = path.replace("\\", "/")
    root = str(Path(codebase_path)).replace("\\", "/").rstrip("/")
    if not root or (normalized != root and not normalized.startswith(root + "/")):
        return None

    suffix = normalized[len(root) :].lstrip("/")
    return str(Path(sprint_workspace) / suffix) if suffix else sprint_workspace


class SprintWorkspace:
    """Sprint 的隔离工作目录：负责 seed → 暴露路径 → merge/discard。

    另外维护一份**任务起点快照**（origin），用于 replan 时回滚 codebase。
    没有它，replan 会把 Sprint 指针倒回 1，而 codebase 里还留着已 merge 的成果 ——
    重跑必然与既有代码冲突，且产生空 diff（见 缺陷 16）。
    """

    def __init__(self, codebase_path: str, task_id: str, sprint: int) -> None:
        self.codebase_path = Path(codebase_path)
        self.task_id = task_id
        self.path = Path(tempfile.gettempdir()) / f"{SPRINT_PREFIX}{task_id}_{sprint}"

    def create(self, *, force_reseed: bool = True) -> str:
        """Seed: 把现有代码完整拷进 sprint workspace，Generator 在这个基础上改。

        Args:
            force_reseed: True (默认) 则清除已有 workspace 重新 seed；
                          False 则保留已有内容（retry 时复用上次的代码）。
        """
        if self.path.exists():
            if force_reseed:
                shutil.rmtree(self.path)
            else:
                logger.info("Sprint workspace preserved for retry: %s", self.path)
                return str(self.path)
        shutil.copytree(self.codebase_path, self.path, ignore=IGNORE_PATTERNS)
        logger.info("Sprint workspace seeded: %s -> %s", self.codebase_path, self.path)
        return str(self.path)

    def merge(self) -> None:
        """PASS 之后：把 workspace 覆盖回 codebase_path，再清理临时目录。"""
        shutil.copytree(self.path, self.codebase_path, dirs_exist_ok=True, ignore=IGNORE_PATTERNS)
        logger.info("Sprint workspace merged: %s -> %s", self.path, self.codebase_path)
        self.discard()

    def discard(self) -> None:
        """FAIL 或合并完成后：丢弃临时目录。"""
        if self.path.exists():
            shutil.rmtree(self.path, ignore_errors=True)
            logger.info("Sprint workspace discarded: %s", self.path)

    # ------------------------------------------------------------ origin snapshot

    def origin_path(self) -> Path:
        """Where the task's starting state is kept."""
        return Path(tempfile.gettempdir()) / f"{ORIGIN_PREFIX}{self.task_id}"

    def ensure_origin_snapshot(self) -> str:
        """Snapshot the codebase the first time this task runs. Idempotent.

        Must happen before any Sprint merges, otherwise the "origin" would
        already contain merged work and rolling back would be a no-op.
        """
        origin = self.origin_path()
        if origin.exists():
            return str(origin)
        shutil.copytree(self.codebase_path, origin, ignore=IGNORE_PATTERNS)
        logger.info("Task origin snapshot taken: %s -> %s", self.codebase_path, origin)
        return str(origin)

    def restore_origin(self) -> bool:
        """Roll the codebase back to the task's starting state.

        Used by replan: re-planning is only coherent if the codebase goes back to
        where the task began. Files added since the snapshot are removed, modified
        files are restored, and ignored paths (``.git`` …) are never touched.

        Returns True when a snapshot existed and the rollback ran.
        """
        origin = self.origin_path()
        if not origin.exists():
            logger.warning("No origin snapshot for task %s — cannot roll back", self.task_id)
            return False

        keep = {
            p.relative_to(origin)
            for p in origin.rglob("*")
            if p.is_file() and not is_ignored(p.relative_to(origin))
        }

        # Delete deepest-first so directories are empty by the time we reach them.
        for path in sorted(self.codebase_path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            rel = path.relative_to(self.codebase_path)
            if is_ignored(rel):
                continue
            if path.is_file() or path.is_symlink():
                if rel not in keep:
                    path.unlink()
            elif path.is_dir() and not any(path.iterdir()):
                path.rmdir()

        shutil.copytree(origin, self.codebase_path, dirs_exist_ok=True, ignore=IGNORE_PATTERNS)
        logger.info("Codebase rolled back to task origin: %s", self.codebase_path)
        return True

    def discard_origin(self) -> None:
        """Drop the snapshot once the task is over."""
        origin = self.origin_path()
        if origin.exists():
            shutil.rmtree(origin, ignore_errors=True)
