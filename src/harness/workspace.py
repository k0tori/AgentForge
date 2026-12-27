"""Sprint workspace lifecycle management.

Provides isolated, seeded working directories for each Sprint,
with merge-on-pass and discard-on-fail semantics.

This replaces the previous approach where Generator created an empty
tempdir (no seed) and Evaluator tested the original codebase_path
(not the Sprint workspace), making computational sensors meaningless.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import cache
from pathlib import Path

try:  # POSIX advisory locking
    import fcntl
except ImportError:  # pragma: no cover - Windows dev machines only
    fcntl = None  # type: ignore[assignment]
    import msvcrt

from src.harness.deadline import DeadlineExceededError, deadline_exceeded
from src.harness.publish_guard import (
    SEED_MANIFEST,
    PublishRejectedError,
    assert_delta_is_publishable,
    assert_destination_is_safe,
    scan_tree,
    tree_delta,
    write_regular_file,
)

logger = logging.getLogger(__name__)
_GIT_ENV_KEYS = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SYSTEMROOT")
_scope: ContextVar[tuple[Path, ExitStack] | None] = ContextVar("task_workspace_scope", default=None)


@cache
def _private_seeds() -> tempfile.TemporaryDirectory:
    """For measurements outside the graph. Never mount this directory into a sandbox."""
    return tempfile.TemporaryDirectory(prefix="agentforge_seeds_")


@contextmanager
def task_workspace_scope() -> Iterator[None]:
    """Own this run's seed and attempts even if a node raises or is cancelled."""
    with tempfile.TemporaryDirectory(prefix="agentforge_run_") as root, ExitStack() as cleanup:
        token = _scope.set((Path(root), cleanup))
        try:
            yield
        finally:
            _scope.reset(token)


def git_subprocess_env() -> dict[str, str]:
    """Environment for git. Host secrets and the rest of the process env stay out."""
    env = {key: os.environ[key] for key in _GIT_ENV_KEYS if key in os.environ}
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_AUTHOR_NAME"] = "AgentForge"
    env["GIT_AUTHOR_EMAIL"] = "agentforge@local"
    env["GIT_COMMITTER_NAME"] = "AgentForge"
    env["GIT_COMMITTER_EMAIL"] = "agentforge@local"
    return env


def _empty_hooks_dir() -> str:
    """A real directory with no hook scripts. /dev/null is not a directory on newer git."""
    path = Path(tempfile.gettempdir()) / "agentforge-empty-hooks"
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


@contextmanager
def _publish_lock(path: Path) -> Iterator[None]:
    """Exclusive lock across processes. A threading.Lock would not do this."""
    digest = hashlib.sha256(str(path.resolve()).encode()).hexdigest()
    directory = Path(tempfile.gettempdir()) / "agentforge-publish-locks"
    directory.mkdir(parents=True, exist_ok=True)
    handle = os.open(directory / digest, os.O_CREAT | os.O_RDWR, 0o644)
    if fcntl is not None:
        fcntl.flock(handle, fcntl.LOCK_EX)
    else:  # pragma: no cover - Windows branch
        # Only seed the locked byte when the file is empty: writing it
        # while another process holds the lock is denied outright, which
        # turned contention into PermissionError instead of waiting.
        # LK_LOCK alone gives up after a few retries, so poll with
        # LK_NBLCK to get flock's block-until-acquired semantics.
        if os.fstat(handle).st_size == 0:
            os.write(handle, b"0")
        os.lseek(handle, 0, os.SEEK_SET)
        while True:
            try:
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.05)
    try:
        yield
    finally:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_UN)
        else:  # pragma: no cover - Windows dev machines only
            os.lseek(handle, 0, os.SEEK_SET)
            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        os.close(handle)

# Names never seeded, merged, or deleted by this module.
IGNORED_NAMES = frozenset(
    {".git", "__pycache__", ".pytest_cache", "node_modules", ".ruff_cache", ".mypy_cache", SEED_MANIFEST}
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
        scope = _scope.get()
        parent = scope[0] if scope else Path(tempfile.gettempdir())
        self._task_root = scope[0] if scope else None
        self.path = parent / f"{SPRINT_PREFIX}{_safe_task_name(task_id)}_{sprint}"
        self.sprint = sprint
        self.residual_branch: str | None = None

    def create(
        self, *, force_reseed: bool = True, preserve_symlinks: bool = False, seed_from: Path | None = None
    ) -> str:
        """Seed: 把现有代码完整拷进 sprint workspace，Generator 在这个基础上改。

        Args:
            force_reseed: True (默认) 则清除已有 workspace 重新 seed；
                          False 则保留已有内容（retry 时复用上次的代码）。
        """
        from src.config import settings

        if settings.SANDBOX_MODE.strip().lower() == "docker":
            from src.harness.sandbox.client import prepare

            if force_reseed or not _executor_attempt(self.path):
                self.path = Path(settings.SANDBOX_WORKSPACE_ROOT) / prepare()
            else:
                logger.info("Sprint workspace preserved for retry: %s", self.path)
                return str(self.path)
        elif self.path.exists() and force_reseed:
            shutil.rmtree(self.path)
        elif self.path.exists():
            logger.info("Sprint workspace preserved for retry: %s", self.path)
            return str(self.path)
        scope = _scope.get()
        if scope is not None:
            scope[1].callback(self.discard)
        shutil.copytree(
            seed_from or self.codebase_path,
            self.path,
            ignore=IGNORE_PATTERNS,
            symlinks=True,
            dirs_exist_ok=True,
        )
        self._write_seed(scan_tree(self.path))
        logger.info("Sprint workspace seeded: %s -> %s", self.codebase_path, self.path)
        return str(self.path)

    def merge(self) -> None:
        """Copy the workspace onto the codebase working tree, then delete the temp dir."""
        shutil.copytree(self.path, self.codebase_path, dirs_exist_ok=True, ignore=IGNORE_PATTERNS)
        logger.info("Sprint workspace merged: %s -> %s", self.path, self.codebase_path)
        self.discard()

    def publish(self) -> str:
        """Commit the workspace onto a new branch. Leave the working tree as it is.

        Returns the branch name. The temp workspace is left in place so the caller
        can discard it after reading the diff.
        """
        if deadline_exceeded():
            raise DeadlineExceededError("PGE deadline exceeded before publish")
        if not self.path.is_dir():
            raise FileNotFoundError(f"Sprint workspace does not exist: {self.path}")
        branch = _branch_name(self.task_id)
        with _publish_lock(self.codebase_path):
            if deadline_exceeded():
                raise DeadlineExceededError("PGE deadline exceeded before publish")
            try:
                branch_name = self._publish_locked(branch)
            except DeadlineExceededError as exc:
                if exc.branch is None and self.residual_branch:
                    raise DeadlineExceededError(str(exc), branch=self.residual_branch) from None
                raise
            except PublishRejectedError as exc:
                if exc.branch is None and self.residual_branch:
                    raise PublishRejectedError(str(exc), branch=self.residual_branch) from None
                raise
        if deadline_exceeded():
            raise DeadlineExceededError(
                "PGE deadline exceeded during publish",
                branch=branch_name,
            )
        return branch_name

    def _publish_locked(self, branch: str) -> str:
        self._require_existing_head()
        self._reject_executable_filters()
        seed = self._read_seed()
        current = scan_tree(self.path)
        added, modified, deleted = tree_delta(seed, current)
        assert_delta_is_publishable(self.path, current, added, modified, deleted)
        if not (added or modified or deleted):
            raise PublishRejectedError("The workspace has no changes to publish.")
        worktree = Path(tempfile.mkdtemp(prefix="agentforge_publish_"))
        try:
            # Materialize the result privately. A rejected change or an empty
            # index must never leave a result ref pointing at the baseline.
            _git(self.codebase_path, "worktree", "add", "--detach", str(worktree), "HEAD")
            head_symlinks = _head_symlink_paths(self.codebase_path)
            for relative in [*added, *modified, *deleted]:
                assert_destination_is_safe(worktree, head_symlinks, relative)
            for relative in [*added, *modified]:
                meta = current[relative]
                if meta["kind"] == "symlink":
                    raise PublishRejectedError(
                        f"Refusing to publish {relative}: symlink changes are not copied onto HEAD."
                    )
                write_regular_file(worktree, relative, (self.path / relative).read_bytes())
            for relative in [*added, *modified]:
                _add_if_trackable(worktree, relative)
            for relative in deleted:
                _git(worktree, "rm", "--ignore-unmatch", "--", relative)
            staged = _git(worktree, "diff", "--cached", "--quiet", "--exit-code", check=False)
            if staged.returncode == 0:
                raise PublishRejectedError("No tracked changes would be added to the result branch.")
            if staged.returncode != 1:
                raise PublishRejectedError("Could not verify the staged result.")
            _git(worktree, "commit", "-m", f"feat(workspace): 应用任务 {self.task_id} 的变更")
            _git(worktree, "branch", "--no-track", branch, "HEAD")
            self.residual_branch = branch
            logger.info("Published sprint workspace to branch %s", branch)
            return branch
        finally:
            _git(self.codebase_path, "worktree", "remove", "--force", str(worktree), check=False)
            if worktree.exists():
                shutil.rmtree(worktree, ignore_errors=True)

    def _require_existing_head(self) -> None:
        """Publish only onto a repository that already has a commit.

        This reads HEAD. It does not init, add, commit, or create a worktree.
        A directory inside another repo is not accepted unless it has its own .git.
        """
        if not (self.codebase_path / ".git").exists():
            raise PublishRejectedError(
                "Refusing to publish: the target is not a Git repository with its own .git. "
                "Publish does not run git init, add, commit, or worktree. "
                "Commit a repository first. No commit or branch was created."
            )
        top = _git(self.codebase_path, "rev-parse", "--show-toplevel", check=False)
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != self.codebase_path.resolve():
            raise PublishRejectedError(
                "Refusing to publish: this directory is not the root of its Git repository. "
                "No commit or branch was created."
            )
        head = _git(self.codebase_path, "rev-parse", "--verify", "HEAD", check=False)
        if head.returncode != 0:
            raise PublishRejectedError(
                "Refusing to publish: this Git repository has no commit on HEAD. "
                "Publish does not create a baseline commit, so clean and smudge filters are not run. "
                "Commit once, then retry. No commit or branch was created."
            )

    def _reject_executable_filters(self) -> None:
        """hooksPath does not stop clean/smudge filters. Refuse them before checkout."""
        config_file = self.codebase_path / ".git" / "config"
        config_text = config_file.read_text(encoding="utf-8", errors="replace") if config_file.is_file() else ""
        if re.search(r"(?im)^\[filter(\s|\])", config_text):
            raise PublishRejectedError(
                "Refusing to publish: .git/config defines a clean/smudge filter. "
                "core.hooksPath does not disable filters, so checkout and git add would run "
                "repository commands on the host. Remove the [filter] section and retry. "
                "No commit or branch was created."
            )
        for attributes in self.codebase_path.rglob(".gitattributes"):
            if ".git" in attributes.parts:
                continue
            text = attributes.read_text(encoding="utf-8", errors="replace")
            if re.search(r"(^|\s)filter=", text):
                raise PublishRejectedError(
                    "Refusing to publish: .gitattributes requests a git filter. "
                    "Publish does not run clean or smudge commands. No commit or branch was created."
                )

    @property
    def _seed_path(self) -> Path:
        if _executor_attempt(self.path):
            # The generator can edit the entire attempt. Keep the trusted
            # baseline beside the origin snapshot, outside its tool roots.
            root = self._task_root or Path(_private_seeds().name)
            return root / f"{self.path.name}.seed.json"
        return Path(str(self.path) + ".seed.json")

    def _write_seed(self, manifest: dict[str, dict[str, str]]) -> None:
        self._seed_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")

    def _read_seed(self) -> dict[str, dict[str, str]]:
        if not self._seed_path.is_file():
            raise PublishRejectedError(
                "Sprint seed manifest is missing. Refusing to guess which files the task changed."
            )
        try:
            loaded = json.loads(self._seed_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise PublishRejectedError("Sprint seed manifest is unreadable.") from None
        if not isinstance(loaded, dict):
            raise PublishRejectedError("Sprint seed manifest is unreadable.")
        return loaded

    def discard(self) -> None:
        """FAIL 或合并完成后：丢弃临时目录。"""
        if self.path.exists():
            if _executor_attempt(self.path):
                # The parent is not writable by the API user, so the directory entry stays.
                for child in list(self.path.iterdir()):
                    if child.is_symlink() or not child.is_dir():
                        child.unlink()
                    else:
                        shutil.rmtree(child)
            else:
                shutil.rmtree(self.path, ignore_errors=True)
            logger.info("Sprint workspace discarded: %s", self.path)
        self._seed_path.unlink(missing_ok=True)

    # ------------------------------------------------------------ origin snapshot

    def origin_path(self) -> Path:
        """Where the task's starting state is kept."""
        scope = _scope.get()
        parent = scope[0] if scope else Path(tempfile.gettempdir())
        return parent / f"{ORIGIN_PREFIX}{_safe_task_name(self.task_id)}"

    def seed_source(self) -> Path:
        """Only a managed run owns a frozen snapshot across sprints.

        A standalone Agent may be invoked with the same label for different
        targets. It must never borrow an old temp snapshot by label.
        """
        if _scope.get() is None:
            return self.codebase_path
        return Path(self.ensure_origin_snapshot())

    def ensure_origin_snapshot(self) -> str:
        """Snapshot the codebase the first time this task runs. Idempotent.

        Must happen before any Sprint merges, otherwise the "origin" would
        already contain merged work and rolling back would be a no-op.
        """
        origin = self.origin_path()
        if origin.exists():
            return str(origin)
        shutil.copytree(self.codebase_path, origin, ignore=IGNORE_PATTERNS, symlinks=True)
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


def _executor_attempt(path: Path) -> bool:
    from src.config import settings
    from src.harness.sandbox.protocol import NAME_RE

    try:
        root = Path(settings.SANDBOX_WORKSPACE_ROOT).resolve()
    except OSError:
        return False
    return path.resolve().parent == root and NAME_RE.fullmatch(path.name) is not None


def published_branch_name(task_id: str) -> str:
    """Branch name publish() would use for this task. It is not an acceptance."""
    return _branch_name(task_id)


def _safe_task_name(task_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", task_id).strip("-") or "task"


def _branch_name(task_id: str) -> str:
    return f"agentforge/{_safe_task_name(task_id)}"


def _writes_git_state(args: tuple[str, ...]) -> bool:
    if not args:
        return False
    if args[0] in {"commit", "add", "init", "branch", "rm"}:
        return True
    return args[0] == "worktree" and len(args) > 1 and args[1] == "add"


def _git(cwd: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    if _writes_git_state(args) and deadline_exceeded():
        raise DeadlineExceededError("PGE deadline exceeded before git")
    command = [
        "git",
        "-c", "user.email=agentforge@local",
        "-c", "user.name=AgentForge",
        "-c", f"core.hooksPath={_empty_hooks_dir()}",
        "-c", "commit.gpgsign=false",
        "-c", "tag.gpgsign=false",
        "-c", "init.defaultBranch=main",
        *args,
    ]
    completed = subprocess.run(
        command,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        env=git_subprocess_env(),
    )
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "git failed").strip()
        raise PublishRejectedError(f"git {' '.join(args)} failed: {detail[:300]}")
    return completed


def _add_if_trackable(repo: Path, relative: str) -> None:
    """Skip files git already ignores. Do not force-add them."""
    ignored = _git(repo, "check-ignore", "-q", "--", relative, check=False)
    if ignored.returncode == 0:
        return
    _git(repo, "add", "--", relative)


def _head_symlink_paths(repo: Path) -> set[str]:
    listed = _git(repo, "ls-tree", "-r", "HEAD", check=False)
    if listed.returncode != 0:
        return set()
    paths: set[str] = set()
    for line in listed.stdout.splitlines():
        meta, _, path = line.partition("\t")
        mode = meta.split(" ", 1)[0]
        if mode == "120000" and path:
            paths.add(path)
    return paths


def _remove_published_path(worktree: Path, relative: str) -> None:
    current = worktree
    for part in Path(relative).parts:
        current = current / part
        if current.is_symlink():
            raise PublishRejectedError(f"Refusing to delete through symlink {relative}")
        if not current.exists():
            return
    if current.is_file():
        current.unlink()
