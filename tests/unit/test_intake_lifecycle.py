"""A finished task drops only its own intake copy."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.task_manager import TaskManager, TaskStatus, task_manager
from src.codebase_archive import import_archive, pack_repository
from src.harness.workspace import published_branch_name
from src.intake_lifecycle import load_task_bundle, settle_intake
from src.main import app
from src.result_branch import bundle_contains_only, install_bundle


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
        stored = tmp_path / "results" / f"{task.task_id}.bundle"
        assert stored.is_file()
        assert not (tmp_path / ".agentforge" / "results").exists()
        assert bundle_contains_only(stored.read_bytes(), branch)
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
        assert not (tmp_path / "results").exists()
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
        assert not (tmp_path / "results").exists()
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


def test_default_database_keeps_the_bundle_under_agentforge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(".agentforge/tasks.sqlite")
    try:
        task = task_manager.create_task("local default", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_result(task.task_id, {"result_branch": branch, "demo_completed": True})
        assert (tmp_path / ".agentforge" / "results" / f"{task.task_id}.bundle").is_file()
        assert not (tmp_path / "results").exists()
        assert not copy.exists()
    finally:
        task_manager.use_memory()


def test_bundle_survives_rebind_beside_the_task_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    database = tmp_path / "var" / "lib" / "agentforge" / "tasks.sqlite"
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(database))
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("persist the branch", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_result(task.task_id, {"result_branch": branch, "demo_completed": True})
        stored = database.parent / "results" / f"{task.task_id}.bundle"
        assert stored.is_file()
        assert not (work / ".agentforge" / "results").exists()
        payload = stored.read_bytes()
        assert bundle_contains_only(payload, branch)
        task_id = str(task.task_id)
        task_manager.use_memory()
        monkeypatch.chdir(tmp_path)
        task_manager.bind(str(database))
        client = TestClient(app)
        exported = client.get(f"/api/v1/tasks/{task_id}/bundle", headers={"X-API-Key": "test-api-key"})
        assert exported.status_code == 200, exported.text
        assert exported.content == payload
        status = client.get(f"/api/v1/tasks/{task_id}", headers={"X-API-Key": "test-api-key"}).json()
        assert status["status"] == "completed"
        assert status["result"]["result_branch"] == branch
    finally:
        task_manager.use_memory()


def test_manager_stores_the_bundle_beside_its_own_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    global_db = tmp_path / "global" / "tasks.sqlite"
    other_db = tmp_path / "other" / "tasks.sqlite"
    task_manager.bind(str(global_db))
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    manager = TaskManager()
    manager.bind(str(other_db))
    try:
        task = manager.create_task("separate database", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        manager.set_result(task.task_id, {"result_branch": branch, "demo_completed": True})
        assert (other_db.parent / "results" / f"{task.task_id}.bundle").is_file()
        assert not (global_db.parent / "results").exists()
        assert not copy.exists()
    finally:
        manager.use_memory()
        task_manager.use_memory()


def test_symlink_results_directory_keeps_the_intake_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    data = tmp_path / "data"
    data.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (data / "results").symlink_to(elsewhere, target_is_directory=True)
    task_manager.bind(str(data / "tasks.sqlite"))
    try:
        task = task_manager.create_task("do not follow", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_result(task.task_id, {"result_branch": branch, "demo_completed": True})
        assert copy.is_dir()
        assert list(elsewhere.iterdir()) == []
        loaded = load_task_bundle(task_id=str(task.task_id), branch=branch, codebase_path=str(copy))
        assert bundle_contains_only(loaded, branch)
    finally:
        task_manager.use_memory()


def test_missing_database_directory_keeps_the_intake_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    branch = "agentforge/00000000-0000-0000-0000-000000000001"
    _point(copy, branch)
    settle_intake(
        task_id="00000000-0000-0000-0000-000000000001",
        status="completed",
        codebase_path=str(copy),
        result_branch=branch,
        database_path=str(tmp_path / "missing" / "tasks.sqlite"),
    )
    assert copy.is_dir()
    assert not (tmp_path / "missing").exists()


def test_failed_intake_does_not_store_a_result_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    database = tmp_path / "data" / "tasks.sqlite"
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("fail", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_error(
            task.task_id,
            "rejected",
            code="demo_rejected",
            result={"result_branch": branch},
        )
        assert not copy.exists()
        assert not (database.parent / "results").exists()
    finally:
        task_manager.use_memory()


def _point(repo: Path, branch: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", f"refs/heads/{branch}", "HEAD"],
        check=True,
        capture_output=True,
    )
