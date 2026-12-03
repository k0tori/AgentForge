"""Installing a result branch does not move HEAD or the worktree."""
from __future__ import annotations

import inspect
import subprocess
from pathlib import Path

import pytest

from src.result_branch import (
    ResultBranchConflictError,
    ResultBranchPushRejectedError,
    export_bundle,
    install_bundle,
    push_branch,
)


def _git(repo: Path, *args: str) -> str:
    command = [
        "git", "-C", str(repo),
        "-c", "user.email=test@local",
        "-c", "user.name=test",
        "-c", "commit.gpgsign=false",
        *args,
    ]
    completed = subprocess.run(command, check=True, capture_output=True, text=True)
    return completed.stdout.strip()


def _repo(path: Path) -> None:
    path.mkdir()
    (path / "src").mkdir()
    (path / "src" / "keep.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "base")


def test_fast_forward_updates_the_branch_without_moving_head(tmp_path: Path):
    repo = tmp_path / "repo"
    _repo(repo)
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    child = _git(repo, "commit-tree", tree, "-p", head, "-m", "result")
    branch = "agentforge/task-1"
    _git(repo, "update-ref", f"refs/heads/{branch}", child)
    payload = export_bundle(repo, branch)
    _git(repo, "update-ref", f"refs/heads/{branch}", head)
    install_bundle(repo, branch, payload)
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "rev-parse", f"refs/heads/{branch}") == child
    assert not (repo / "src" / "ping.py").exists()
    install_bundle(repo, branch, payload)
    assert _git(repo, "rev-parse", f"refs/heads/{branch}") == child
    other = _git(repo, "commit-tree", tree, "-m", "conflict")
    _git(repo, "update-ref", f"refs/heads/{branch}", other)
    with pytest.raises(ResultBranchConflictError):
        install_bundle(repo, branch, payload)
    assert _git(repo, "rev-parse", f"refs/heads/{branch}") == other
    assert _git(repo, "rev-parse", "HEAD") == head


def test_push_fast_forwards_one_branch_and_refuses_to_rewind(tmp_path: Path):
    assert "--force" not in inspect.getsource(push_branch)
    repo = tmp_path / "repo"
    _repo(repo)
    head = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    child = _git(repo, "commit-tree", tree, "-p", head, "-m", "result")
    branch = "agentforge/task-1"
    _git(repo, "update-ref", f"refs/heads/{branch}", child)
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    _git(repo, "remote", "add", "origin", str(bare))
    push_branch(repo, branch)
    assert _remote_sha(bare, branch) == child
    assert _git(repo, "rev-parse", "HEAD") == head
    assert _git(repo, "rev-parse", f"refs/heads/{branch}") == child
    assert _git(repo, "for-each-ref", "--format=%(refname)", "refs/remotes") == ""
    other = _git(repo, "commit-tree", tree, "-m", "conflict")
    subprocess.run(
        ["git", "--git-dir", str(bare), "fetch", str(repo), f"{other}:refs/conflict-tmp"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "--git-dir", str(bare), "update-ref", f"refs/heads/{branch}", other],
        check=True,
        capture_output=True,
    )
    with pytest.raises(ResultBranchPushRejectedError):
        push_branch(repo, branch, "origin")
    assert _remote_sha(bare, branch) == other
    assert _git(repo, "rev-parse", f"refs/heads/{branch}") == child
    assert _git(repo, "rev-parse", "HEAD") == head


def _remote_sha(bare: Path, branch: str) -> str:
    listed = subprocess.run(
        ["git", "ls-remote", str(bare), f"refs/heads/{branch}"],
        check=True,
        capture_output=True,
        text=True,
    )
    return listed.stdout.split()[0] if listed.stdout.strip() else ""
