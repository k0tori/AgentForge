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
