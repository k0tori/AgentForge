"""A finished task drops only its own intake copy."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from src.api.task_manager import TaskStatus, task_manager
from src.codebase_archive import import_archive, pack_repository
from src.harness.workspace import published_branch_name
from src.intake_lifecycle import load_task_bundle, settle_intake
from src.result_branch import install_bundle


def _repo(path: Path) -> None:
    path.mkdir()
    (path / "src").mkdir()
    (path / "src" / "keep.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    git = ["git", "-c", "user.email=test@local", "-c", "user.name=test", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", "base"], cwd=path, check=True, capture_output=True)


def test_completed_task_removes_only_its_token_and_keeps_the_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    first = Path(import_archive(pack_repository(source)))
    second = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    try:
        task = task_manager.create_task("keep the branch", str(first))
        branch = published_branch_name(str(task.task_id))
        subprocess.run(
            ["git", "-C", str(first), "update-ref", f"refs/heads/{branch}", "HEAD"],
            check=True,
            capture_output=True,
        )
        task_manager.set_result(task.task_id, {"result_branch": branch, "demo_completed": True})
        assert not first.exists()
        assert second.is_dir()
        payload = load_task_bundle(task_id=str(task.task_id), branch=branch, codebase_path=str(first))
        kept = tmp_path / "kept"
        _repo(kept)
        head = subprocess.check_output(["git", "-C", str(kept), "rev-parse", "HEAD"], text=True).strip()
        install_bundle(kept, branch, payload)
        assert subprocess.check_output(["git", "-C", str(kept), "rev-parse", "HEAD"], text=True).strip() == head
        shown = subprocess.check_output(["git", "-C", str(kept), "rev-parse", f"refs/heads/{branch}"], text=True)
        assert shown.strip()
    finally:
        task_manager.use_memory()
        if second.exists():
            import shutil
            shutil.rmtree(second, ignore_errors=True)


def test_failed_task_removes_intake_and_leaves_another_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    outside = tmp_path / "outside"
    _repo(outside)
    head = subprocess.check_output(["git", "-C", str(outside), "rev-parse", "HEAD"], text=True).strip()
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    try:
        failed = task_manager.create_task("fail", str(copy))
        task_manager.set_error(failed.task_id, "rejected", code="demo_rejected")
        assert not copy.exists()
        untouched = task_manager.create_task("outside", str(outside))
        task_manager.set_error(untouched.task_id, "rejected", code="demo_rejected")
        assert outside.is_dir()
        assert (outside / "src" / "keep.py").is_file()
        assert subprocess.check_output(["git", "-C", str(outside), "rev-parse", "HEAD"], text=True).strip() == head
    finally:
        task_manager.use_memory()


def test_interrupted_task_removes_only_its_intake_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    other = Path(import_archive(pack_repository(source)))
    database = tmp_path / "tasks.sqlite"
    task_manager.bind(str(database))
    try:
        running = task_manager.create_task("running", str(copy))
        task_manager.update_status(running.task_id, TaskStatus.RUNNING)
        task_manager.use_memory()
        task_manager.bind(str(database))
        assert not copy.exists()
        assert other.is_dir()
        loaded = task_manager.get_task(running.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.INTERRUPTED
    finally:
        task_manager.use_memory()
        if other.exists():
            import shutil
            shutil.rmtree(other, ignore_errors=True)


def test_settle_refuses_a_path_outside_intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    head = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    settle_intake(
        task_id="00000000-0000-0000-0000-000000000000",
        status="failed",
        codebase_path=str(source),
        result_branch=None,
    )
    assert source.is_dir()
    assert subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip() == head
