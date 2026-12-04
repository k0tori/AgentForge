"""Export and install one result branch without checking it out.

The API builds a git bundle from its own copy. The CLI writes that branch into
the repository it was given. Neither step moves HEAD or edits the worktree.
"""
from __future__ import annotations

import os
import re
import subprocess
import tempfile
from pathlib import Path

MAX_BUNDLE = 32 * 1024 * 1024
_BRANCH = re.compile(r"agentforge/[A-Za-z0-9._-]{1,200}\Z")


class BundleRejectedError(ValueError):
    """The bundle or repository cannot be used."""


class ResultBranchConflictError(BundleRejectedError):
    """A local branch of this name exists and cannot move forward."""


class ResultBranchPushRejectedError(BundleRejectedError):
    """The remote ref exists and cannot fast-forward to this result."""


def recorded_branch_state(repo: Path, branch: str) -> str:
    """Whether ``refs/heads/<branch>`` is already in ``repo``.

    Returns ``present``, ``absent``, or ``unknown``. This does not create a ref
    and does not substitute another name.
    """
    try:
        _require_branch(branch)
        _require_repo(repo)
        completed = _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}")
    except (BundleRejectedError, OSError, subprocess.SubprocessError):
        return "unknown"
    if completed.returncode == 0 and completed.stdout.strip():
        return "present"
    if completed.returncode != 0:
        return "absent"
    return "unknown"


def bundle_contains_only(payload: bytes, branch: str) -> bool:
    """True when the bundle advertises exactly one branch ref."""
    try:
        _require_branch(branch)
        tips = _bundle_tips(Path(tempfile.gettempdir()), payload)
    except BundleRejectedError:
        return False
    return list(tips) == [f"refs/heads/{branch}"]


def export_bundle(repo: Path, branch: str) -> bytes:
    """Read one branch out of a repository. This does not update any ref."""
    _require_branch(branch)
    _require_repo(repo)
    if _git(repo, "rev-parse", "--verify", f"refs/heads/{branch}").returncode != 0:
        raise BundleRejectedError("result branch is not available")
    fd, name = tempfile.mkstemp(prefix="agentforge-bundle-")
    os.close(fd)
    try:
        created = _git(repo, "bundle", "create", name, f"refs/heads/{branch}")
        if created.returncode != 0:
            raise BundleRejectedError("result branch is not available")
        payload = Path(name).read_bytes()
    finally:
        Path(name).unlink(missing_ok=True)
    if not payload or len(payload) > MAX_BUNDLE:
        raise BundleRejectedError("result bundle is too large")
    tips = _bundle_tips(repo, payload)
    if list(tips) != [f"refs/heads/{branch}"]:
        raise BundleRejectedError("result branch is not available")
    return payload


def install_bundle(repo: Path, branch: str, payload: bytes) -> None:
    """Record the bundle tip as a local branch. Refuse to rewind an existing ref."""
    _require_branch(branch)
    if not payload or len(payload) > MAX_BUNDLE:
        raise BundleRejectedError("result bundle is too large")
    _require_repo(repo)
    head_before = _git_out(repo, "rev-parse", "HEAD")
    current = _git(repo, "symbolic-ref", "--quiet", "HEAD")
    if current.returncode == 0 and current.stdout.strip() == f"refs/heads/{branch}":
        raise BundleRejectedError("refusing to move the current HEAD")
    fd, name = tempfile.mkstemp(prefix="agentforge-result-")
    os.close(fd)
    try:
        Path(name).write_bytes(payload)
        tips = _bundle_tips(repo, payload)
        full = f"refs/heads/{branch}"
        if list(tips) != [full]:
            raise BundleRejectedError("result bundle does not contain only the expected branch")
        tip = tips[full]
        existing = _git(repo, "rev-parse", "--verify", full)
        existing_sha = existing.stdout.strip() if existing.returncode == 0 else ""
        if existing_sha == tip:
            return
        fetched = _git(repo, "fetch", "--no-tags", name, full)
        if fetched.returncode != 0:
            raise BundleRejectedError("could not read the result branch")
        if _git_out(repo, "rev-parse", "FETCH_HEAD") != tip:
            raise BundleRejectedError("could not read the result branch")
        if existing_sha:
            ancestor = _git(repo, "merge-base", "--is-ancestor", existing_sha, tip)
            if ancestor.returncode != 0:
                raise ResultBranchConflictError(
                    f"local ref {branch} already exists and is not the same commit or a fast-forward"
                )
        updated = _git(repo, "update-ref", full, tip)
        if updated.returncode != 0:
            raise BundleRejectedError("could not record the result branch")
        if _git_out(repo, "rev-parse", "HEAD") != head_before:
            if existing_sha:
                _git(repo, "update-ref", full, existing_sha)
            else:
                _git(repo, "update-ref", "-d", full)
            raise BundleRejectedError("refusing to move the current HEAD")
    finally:
        Path(name).unlink(missing_ok=True)


def push_branch(repo: Path, branch: str, remote: str = "origin") -> None:
    """Fast-forward one result branch. This command does not use a force option."""
    _require_branch(branch)
    _require_repo(repo)
    head_before = _git_out(repo, "rev-parse", "HEAD")
    full = f"refs/heads/{branch}"
    local = _git(repo, "rev-parse", "--verify", full)
    if local.returncode != 0:
        raise BundleRejectedError("result branch is not available")
    local_sha = local.stdout.strip()
    refs_before = _ref_map(repo)
    url = _remote_url(repo, remote)
    pushed = _git(repo, "push", "--no-tags", url, f"{full}:{full}")
    _drop_push_bookkeeping(repo, branch, refs_before)
    if pushed.returncode != 0:
        if _ref_map(repo) != refs_before or _git_out(repo, "rev-parse", "HEAD") != head_before:
            raise BundleRejectedError("refusing to rewrite local refs after a rejected push")
        detail = (pushed.stderr or pushed.stdout or "").lower()
        rejected = (
            "non-fast-forward" in detail
            or "[rejected]" in detail
            or "updates were rejected" in detail
            or "failed to push some refs" in detail
        )
        if rejected:
            raise ResultBranchPushRejectedError(
                f"remote ref {branch} already exists and is not a fast-forward"
            )
        raise BundleRejectedError("could not push the result branch")
    remote_sha = _ls_remote(repo, url, full)
    if remote_sha != local_sha:
        raise BundleRejectedError("could not push the result branch")
    if _git_out(repo, "rev-parse", "HEAD") != head_before:
        raise BundleRejectedError("refusing to move the current HEAD")
    if _git_out(repo, "rev-parse", "--verify", full) != local_sha:
        raise BundleRejectedError("refusing to rewrite the local result branch")
    if _ref_map(repo) != refs_before:
        raise BundleRejectedError("refusing to rewrite local refs other than the result branch")


def _remote_url(repo: Path, remote: str) -> str:
    if "\n" in remote or "\x00" in remote or not remote.strip():
        raise BundleRejectedError("remote is not allowed")
    if remote.startswith(("file://", "/", "./", "../")):
        return remote
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,100}", remote):
        raise BundleRejectedError("remote name is not allowed")
    found = _git(repo, "remote", "get-url", remote)
    url = found.stdout.strip()
    if found.returncode != 0 or not url:
        raise BundleRejectedError(f"remote {remote} is not configured")
    return url


def _ls_remote(repo: Path, url: str, full: str) -> str:
    listed = _git(repo, "ls-remote", url, full)
    if listed.returncode != 0:
        raise BundleRejectedError("could not read the remote result branch")
    lines = [line for line in listed.stdout.splitlines() if line.strip()]
    if not lines:
        return ""
    return lines[0].split()[0]


def _ref_map(repo: Path) -> dict[str, str]:
    listed = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)")
    if listed.returncode != 0:
        raise BundleRejectedError("could not read local refs")
    refs: dict[str, str] = {}
    for line in listed.stdout.splitlines():
        name, _, sha = line.rpartition(" ")
        if name and sha:
            refs[name] = sha
    return refs


def _drop_push_bookkeeping(repo: Path, branch: str, before: dict[str, str]) -> None:
    """Remove remote-tracking refs a URL push may add. Leave every other ref untouched."""
    after = _ref_map(repo)
    for name, sha in after.items():
        if name in before and before[name] == sha:
            continue
        if name.startswith("refs/remotes/") and name.endswith(f"/{branch}"):
            _git(repo, "update-ref", "-d", name)
            continue
        if name not in before:
            _git(repo, "update-ref", "-d", name)
        else:
            _git(repo, "update-ref", name, before[name])


def _require_branch(branch: str) -> None:
    if not _BRANCH.fullmatch(branch):
        raise BundleRejectedError("refusing to use this branch name")


def _require_repo(repo: Path) -> None:
    if repo.is_symlink() or not repo.is_dir():
        raise BundleRejectedError("codebase must be a real git repository")
    git_dir = repo / ".git"
    if git_dir.is_symlink() or not git_dir.is_dir():
        raise BundleRejectedError("codebase must contain its own .git directory")
    if _git(repo, "rev-parse", "--verify", "HEAD").returncode != 0:
        raise BundleRejectedError("repository has no HEAD; refusing to git init or create a baseline")


def _bundle_tips(repo: Path, payload: bytes) -> dict[str, str]:
    fd, name = tempfile.mkstemp(prefix="agentforge-list-")
    os.close(fd)
    try:
        Path(name).write_bytes(payload)
        listed = _git(repo, "bundle", "list-heads", name)
    finally:
        Path(name).unlink(missing_ok=True)
    if listed.returncode != 0:
        raise BundleRejectedError("result bundle is not readable")
    tips: dict[str, str] = {}
    for line in listed.stdout.splitlines():
        sha, _, ref = line.partition(" ")
        if not sha or not ref:
            raise BundleRejectedError("result bundle is not readable")
        tips[ref.strip()] = sha.strip()
    return tips


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", "-c", "fetch.recurseSubmodules=false", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except FileNotFoundError as exc:
        raise BundleRejectedError("git is required") from exc


def _git_out(repo: Path, *args: str) -> str:
    completed = _git(repo, *args)
    if completed.returncode != 0:
        raise BundleRejectedError("repository has no HEAD; refusing to git init or create a baseline")
    return completed.stdout.strip()
