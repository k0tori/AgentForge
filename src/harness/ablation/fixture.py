"""Disposable Git fixtures for experiments and the opt-in model smoke."""
from __future__ import annotations

import shutil
from pathlib import Path

from src.harness.publish_guard import is_sensitive_path
from src.harness.workspace import IGNORED_NAMES, _git, published_branch_name

_TAG_FILES = {
    "src/models/tag.py", "src/routers/tag.py", "src/schemas/tag.py",
    "src/services/tag.py", "tests/test_tag.py",
}


def copy_fixture(source: Path, destination: Path, *, pre_tag: bool = False) -> Path:
    """Create a baseline only in a fresh copy. Never initialise or reset the source."""
    if destination.resolve().is_relative_to(source.resolve()):
        raise ValueError("The experiment directory must be outside the source fixture")
    exclude = shutil.ignore_patterns(*IGNORED_NAMES, "*.pyc", ".agentforge", ".venv*", "venv")

    def ignored(directory: str, names: list[str]) -> set[str]:
        skipped = exclude(directory, names) | {name for name in names if is_sensitive_path(name)}
        if pre_tag:
            relative = Path(directory).relative_to(source)
            skipped.update(name for name in names if (relative / name).as_posix() in _TAG_FILES)
        return skipped

    shutil.copytree(source, destination, symlinks=True, ignore=ignored)
    if any(path.is_symlink() for path in destination.rglob("*")):
        raise ValueError("The experiment fixture must not contain symbolic links")
    if pre_tag:
        entry = destination / "src/main.py"
        lines = entry.read_text(encoding="utf-8").splitlines(keepends=True)
        registration = {
            "from src.routers.tag import router as tag_router",
            'app.include_router(tag_router, prefix="/api/v1")',
        }
        baseline = "".join(line for line in lines if line.strip() not in registration)
        if "tag_router" in baseline or "src.routers.tag" in baseline:
            raise ValueError("Unexpected Tag registration in the toy project")
        entry.write_text(baseline, encoding="utf-8")
    _git(destination, "init", "-b", "main")
    _git(destination, "add", "-A")
    _git(destination, "commit", "-m", "test(ablation): 保存独立实验基线")
    return destination


def checkout_result(source: Path, destination: Path, task_id: str, branch: str) -> Path:
    """Check out exactly this run's committed result for independent measurement."""
    if branch != published_branch_name(task_id):
        raise ValueError("The reported branch does not belong to this task")
    ref = f"refs/heads/{branch}"
    tip = _git(source, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()
    _git(source, "worktree", "add", "--detach", str(destination.resolve()), tip)
    return destination
