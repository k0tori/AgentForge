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


def _symlink_dir(link: Path, target: Path) -> None:
    """Create a directory symlink, or skip where the platform needs a
    privilege this environment does not have (Windows WinError 1314)."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create symlinks on this platform")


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
    _symlink_dir(data / "results", elsewhere)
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
    """A missing recorded branch is not invented from the expected name."""
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    database = tmp_path / "data" / "tasks.sqlite"
    task_manager.bind(str(database))
    try:
        plain = Path(import_archive(pack_repository(source)))
        missing = task_manager.create_task("fail", str(plain))
        task_manager.set_error(missing.task_id, "rejected", code="demo_rejected")
        assert not plain.exists()

        named = Path(import_archive(pack_repository(source)))
        decoy = task_manager.create_task("decoy", str(named))
        expected = published_branch_name(str(decoy.task_id))
        _point(named, "agentforge/decoy-only")
        task_manager.set_error(
            decoy.task_id,
            f"Branch {expected} is not an accepted result.",
            code="publish_rejected",
            result={
                "result_branch": expected,
                "acceptance": "failed",
                "final_verdict": "FAIL",
                "demo_completed": False,
            },
        )
        assert not named.exists()
        saved = task_manager.get_task(decoy.task_id)
        assert saved is not None
        assert saved.status == TaskStatus.FAILED
        assert saved.result["acceptance"] == "failed"
        assert saved.result["final_verdict"] == "FAIL"

        running_copy = Path(import_archive(pack_repository(source)))
        running = task_manager.create_task("running", str(running_copy))
        task_manager.update_status(running.task_id, TaskStatus.RUNNING)
        task_manager.use_memory()
        task_manager.bind(str(database))
        loaded = task_manager.get_task(running.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.INTERRUPTED
        assert loaded.result is None or not (loaded.result or {}).get("result_branch")
        assert published_branch_name(str(running.task_id)) in (loaded.error or "")
        assert "not an accepted result" in (loaded.error or "")
        assert not running_copy.exists()
        assert not (database.parent / "results").exists()
        monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
        monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(database))
        client = TestClient(app)
        for task_id in (decoy.task_id, running.task_id, missing.task_id):
            denied = client.get(f"/api/v1/tasks/{task_id}/bundle")
            assert denied.status_code == 401
            exported = client.get(f"/api/v1/tasks/{task_id}/bundle", headers={"X-API-Key": "test-api-key"})
            assert exported.status_code == 404, exported.text
    finally:
        task_manager.use_memory()


def test_recorded_existing_branch_is_stored_for_failed_and_interrupted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(tmp_path / "data" / "tasks.sqlite"))
    source = tmp_path / "source"
    _repo(source)
    database = tmp_path / "data" / "tasks.sqlite"
    task_manager.bind(str(database))
    try:
        rejected_copy = Path(import_archive(pack_repository(source)))
        rejected = task_manager.create_task("rejected", str(rejected_copy))
        rejected_branch = published_branch_name(str(rejected.task_id))
        _point(rejected_copy, rejected_branch)
        task_manager.update_status(rejected.task_id, TaskStatus.RUNNING)
        task_manager.set_error(
            rejected.task_id,
            f"Branch {rejected_branch} was left for inspection and is not an accepted result.",
            code="publish_rejected",
            result={
                "final_verdict": "FAIL",
                "error_code": "publish_rejected",
                "acceptance": "failed",
                "demo_completed": False,
                "result_branch": rejected_branch,
            },
        )
        saved = task_manager.get_task(rejected.task_id)
        assert saved is not None
        assert saved.status == TaskStatus.FAILED
        assert saved.result["acceptance"] == "failed"
        assert saved.result["final_verdict"] == "FAIL"
        assert saved.result["demo_completed"] is False
        assert not rejected_copy.exists()
        rejected_bundle = database.parent / "results" / f"{rejected.task_id}.bundle"
        assert bundle_contains_only(rejected_bundle.read_bytes(), rejected_branch)

        running_copy = Path(import_archive(pack_repository(source)))
        running = task_manager.create_task("still publishing", str(running_copy))
        running_branch = published_branch_name(str(running.task_id))
        _point(running_copy, running_branch)
        task_manager.update_status(running.task_id, TaskStatus.RUNNING)
        task_manager.record_branch(running.task_id, running_branch)
        still_running = task_manager.get_task(running.task_id)
        assert still_running is not None
        assert still_running.status == TaskStatus.RUNNING
        assert still_running.result["acceptance"] == "not_run"
        assert still_running.result["demo_completed"] is False
        assert running_copy.is_dir()
        assert not (database.parent / "results" / f"{running.task_id}.bundle").exists()
        task_manager.use_memory()
        task_manager.bind(str(database))
        interrupted = task_manager.get_task(running.task_id)
        assert interrupted is not None
        assert interrupted.status == TaskStatus.INTERRUPTED
        assert interrupted.result["result_branch"] == running_branch
        assert interrupted.result["acceptance"] == "not_run"
        assert interrupted.result["demo_completed"] is False
        assert interrupted.result.get("final_verdict") is None
        assert "did not succeed" in (interrupted.error or "")
        assert "not an accepted result" in (interrupted.error or "")
        assert running_branch in (interrupted.error or "")
        assert not running_copy.exists()
        running_bundle = database.parent / "results" / f"{running.task_id}.bundle"
        assert bundle_contains_only(running_bundle.read_bytes(), running_branch)

        client = TestClient(app)
        denied = client.get(f"/api/v1/tasks/{running.task_id}/bundle")
        assert denied.status_code == 401
        exported = client.get(
            f"/api/v1/tasks/{running.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert exported.status_code == 200, exported.text
        assert exported.content == running_bundle.read_bytes()
        failed_export = client.get(
            f"/api/v1/tasks/{rejected.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert failed_export.status_code == 200, failed_export.text
        assert failed_export.content == rejected_bundle.read_bytes()
        shown = client.get(f"/api/v1/tasks/{running.task_id}", headers={"X-API-Key": "test-api-key"}).json()
        assert shown["status"] == "interrupted"
        assert shown["result"]["acceptance"] == "not_run"
        assert shown["result"].get("final_verdict") is None
        rejected_shown = client.get(
            f"/api/v1/tasks/{rejected.task_id}",
            headers={"X-API-Key": "test-api-key"},
        ).json()
        assert rejected_shown["status"] == "failed"
        assert rejected_shown["result"]["final_verdict"] == "FAIL"
        assert rejected_shown["result"]["acceptance"] == "failed"
    finally:
        task_manager.use_memory()


def test_failed_bundle_save_keeps_the_intake_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    data = tmp_path / "data"
    data.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _symlink_dir(data / "results", elsewhere)
    task_manager.bind(str(data / "tasks.sqlite"))
    try:
        task = task_manager.create_task("do not follow", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_error(
            task.task_id,
            "rejected",
            code="publish_rejected",
            result={"result_branch": branch, "acceptance": "failed", "final_verdict": "FAIL"},
        )
        assert copy.is_dir()
        assert list(elsewhere.iterdir()) == []
        assert task_manager.get_task(task.task_id).status == TaskStatus.FAILED
    finally:
        task_manager.use_memory()


def test_unreadable_intake_is_kept_when_a_branch_name_was_recorded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    import shutil

    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    shutil.rmtree(copy / ".git")
    branch = "agentforge/00000000-0000-0000-0000-000000000002"
    settle_intake(
        task_id="00000000-0000-0000-0000-000000000002",
        status="failed",
        codebase_path=str(copy),
        result_branch=branch,
        database_path=str(tmp_path / "data" / "tasks.sqlite"),
    )
    assert copy.is_dir()
    assert not (tmp_path / "data").exists()


def test_unrecorded_ref_is_stored_for_an_interrupted_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A ref written before result_branch is recorded survives settlement."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    database = tmp_path / "data" / "tasks.sqlite"
    monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(database))
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("branch already written", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.update_status(task.task_id, TaskStatus.RUNNING)
        task_manager.use_memory()
        task_manager.bind(str(database))
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.INTERRUPTED
        assert loaded.error_code is None
        assert loaded.result == {"result_branch": branch}
        assert loaded.error == (
            "Process restarted while this task was in progress. "
            "It was not resumed and did not succeed. "
            f"Branch {branch} is not an accepted result."
        )
        assert not copy.exists()
        stored = database.parent / "results" / f"{task.task_id}.bundle"
        payload = stored.read_bytes()
        assert bundle_contains_only(payload, branch)
        client = TestClient(app)
        denied = client.get(f"/api/v1/tasks/{task.task_id}/bundle")
        assert denied.status_code == 401
        exported = client.get(
            f"/api/v1/tasks/{task.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert exported.status_code == 200, exported.text
        assert exported.content == payload
        shown = client.get(f"/api/v1/tasks/{task.task_id}", headers={"X-API-Key": "test-api-key"}).json()
        assert shown["status"] == "interrupted"
        assert shown["result"] == {"result_branch": branch}
        assert shown["error_code"] is None
        task_manager.use_memory()
        task_manager.bind(str(database))
        again = client.get(
            f"/api/v1/tasks/{task.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert again.status_code == 200, again.text
        assert again.content == payload
        status = client.get(f"/api/v1/tasks/{task.task_id}", headers={"X-API-Key": "test-api-key"}).json()
        assert status["status"] == "interrupted"
        assert status["result"] == {"result_branch": branch}
    finally:
        task_manager.use_memory()


def test_blank_result_branch_is_recovered_from_the_intake_ref(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    database = tmp_path / "data" / "tasks.sqlite"
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("blank recorded name", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.update_status(task.task_id, TaskStatus.RUNNING)
        running = task_manager.get_task(task.task_id)
        assert running is not None
        running.result = {"result_branch": "   ", "acceptance": "failed", "demo_completed": False}
        task_manager._persist(running)
        task_manager.use_memory()
        task_manager.bind(str(database))
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.INTERRUPTED
        assert loaded.result["result_branch"] == branch
        assert loaded.result["acceptance"] == "failed"
        assert loaded.result["demo_completed"] is False
        assert loaded.result.get("final_verdict") is None
        assert branch in (loaded.error or "")
        assert "not an accepted result" in (loaded.error or "")
        assert not copy.exists()
        stored = database.parent / "results" / f"{task.task_id}.bundle"
        assert bundle_contains_only(stored.read_bytes(), branch)
    finally:
        task_manager.use_memory()


def test_unrecorded_ref_is_stored_for_a_failed_task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The intake ref is recorded. A different name in the error is not."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    database = tmp_path / "data" / "tasks.sqlite"
    monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(database))
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("failed before the name was stored", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        decoy = "agentforge/mentioned-only-in-the-error"
        message = f"Branch {decoy} was left for inspection and is not an accepted result."
        task_manager.set_error(
            task.task_id,
            message,
            code="publish_rejected",
            result={
                "final_verdict": "FAIL",
                "acceptance": "failed",
                "demo_completed": False,
                "note": message,
            },
        )
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.error == message
        assert loaded.error_code == "publish_rejected"
        assert loaded.result["result_branch"] == branch
        assert loaded.result["result_branch"] != decoy
        assert loaded.result["acceptance"] == "failed"
        assert loaded.result["final_verdict"] == "FAIL"
        assert loaded.result["demo_completed"] is False
        assert loaded.result["note"] == message
        assert not copy.exists()
        stored = database.parent / "results" / f"{task.task_id}.bundle"
        payload = stored.read_bytes()
        assert bundle_contains_only(payload, branch)
        client = TestClient(app)
        exported = client.get(
            f"/api/v1/tasks/{task.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert exported.status_code == 200, exported.text
        assert exported.content == payload
        shown = client.get(f"/api/v1/tasks/{task.task_id}", headers={"X-API-Key": "test-api-key"}).json()
        assert shown["status"] == "failed"
        assert shown["result"]["result_branch"] == branch
        assert shown["result"]["acceptance"] == "failed"
        assert shown["result"]["final_verdict"] == "FAIL"
        assert shown["result"]["demo_completed"] is False
    finally:
        task_manager.use_memory()


def test_missing_expected_ref_is_not_invented_from_the_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    database = tmp_path / "data" / "tasks.sqlite"
    monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(database))
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("name only in the error", str(copy))
        branch = published_branch_name(str(task.task_id))
        message = f"Branch {branch} is not an accepted result."
        task_manager.set_error(
            task.task_id,
            message,
            code="publish_rejected",
            result={"acceptance": "failed", "final_verdict": "FAIL", "demo_completed": False},
        )
        assert not copy.exists()
        assert not (database.parent / "results").exists()
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.error == message
        assert not loaded.result.get("result_branch")
        assert loaded.result["acceptance"] == "failed"
        assert loaded.result["final_verdict"] == "FAIL"
        assert loaded.result["demo_completed"] is False
        client = TestClient(app)
        exported = client.get(
            f"/api/v1/tasks/{task.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert exported.status_code == 404, exported.text
    finally:
        task_manager.use_memory()


def test_expected_ref_on_another_intake_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    database = tmp_path / "data" / "tasks.sqlite"
    blob = pack_repository(source)
    mine = Path(import_archive(blob))
    other = Path(import_archive(blob))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("this intake has no ref", str(mine))
        branch = published_branch_name(str(task.task_id))
        _point(other, branch)
        task_manager.set_error(
            task.task_id,
            f"Branch {branch} is not an accepted result.",
            code="publish_rejected",
        )
        assert not mine.exists()
        assert other.is_dir()
        assert not (database.parent / "results").exists()
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.result is None or not loaded.result.get("result_branch")
        listed = subprocess.check_output(
            ["git", "-C", str(other), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        )
        assert listed.strip()
    finally:
        task_manager.use_memory()
        if other.exists():
            import shutil

            shutil.rmtree(other, ignore_errors=True)


def test_recorded_missing_name_is_not_replaced_by_the_expected_ref(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    database = tmp_path / "data" / "tasks.sqlite"
    copy = Path(import_archive(pack_repository(source)))
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("recorded name wins", str(copy))
        expected = published_branch_name(str(task.task_id))
        _point(copy, expected)
        missing = "agentforge/recorded-but-missing"
        task_manager.set_error(
            task.task_id,
            f"Branch {expected} is not an accepted result.",
            code="publish_rejected",
            result={
                "result_branch": missing,
                "acceptance": "failed",
                "final_verdict": "FAIL",
                "demo_completed": False,
            },
        )
        assert not copy.exists()
        assert not (database.parent / "results").exists()
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert loaded.result["result_branch"] == missing
        assert loaded.result["acceptance"] == "failed"
        assert loaded.result["final_verdict"] == "FAIL"
        assert loaded.result["demo_completed"] is False
    finally:
        task_manager.use_memory()


def test_unrecorded_save_failure_keeps_the_intake_and_the_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    data = tmp_path / "data"
    data.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    _symlink_dir(data / "results", elsewhere)
    task_manager.bind(str(data / "tasks.sqlite"))
    try:
        task = task_manager.create_task("do not follow an unrecorded ref", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_error(
            task.task_id,
            "rejected before the name was stored",
            code="publish_rejected",
            result={"acceptance": "failed", "final_verdict": "FAIL", "demo_completed": False},
        )
        assert copy.is_dir()
        assert list(elsewhere.iterdir()) == []
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert not loaded.result.get("result_branch")
        assert loaded.result["acceptance"] == "failed"
        assert loaded.result["demo_completed"] is False
    finally:
        task_manager.use_memory()


def test_unrecorded_write_failure_keeps_the_intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("src.config.settings.API_KEY", "test-api-key")
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    database = tmp_path / "data" / "tasks.sqlite"
    monkeypatch.setattr("src.config.settings.TASK_DB_PATH", str(database))
    task_manager.bind(str(database))
    original = TaskManager._persist

    def exploding(self, task):
        recorded = ""
        if isinstance(task.result, dict):
            recorded = str(task.result.get("result_branch") or "")
        if task.status == TaskStatus.FAILED and recorded.startswith("agentforge/"):
            raise OSError("cannot write the result branch")
        return original(self, task)

    monkeypatch.setattr(TaskManager, "_persist", exploding)
    try:
        task = task_manager.create_task("write back fails", str(copy))
        branch = published_branch_name(str(task.task_id))
        _point(copy, branch)
        task_manager.set_error(
            task.task_id,
            "Branch agentforge/only-in-the-error is not an accepted result.",
            code="publish_rejected",
            result={"acceptance": "failed", "final_verdict": "FAIL", "demo_completed": False},
        )
        assert copy.is_dir()
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert not loaded.result.get("result_branch")
        assert loaded.result["acceptance"] == "failed"
        assert loaded.result["final_verdict"] == "FAIL"
        assert loaded.result["demo_completed"] is False
        assert loaded.error_code == "publish_rejected"
        client = TestClient(app)
        exported = client.get(
            f"/api/v1/tasks/{task.task_id}/bundle",
            headers={"X-API-Key": "test-api-key"},
        )
        assert exported.status_code == 404, exported.text
    finally:
        task_manager.use_memory()


def test_unreadable_unrecorded_ref_keeps_the_intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import shutil

    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    database = tmp_path / "data" / "tasks.sqlite"
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("git dir disappeared", str(copy))
        _point(copy, published_branch_name(str(task.task_id)))
        shutil.rmtree(copy / ".git")
        task_manager.set_error(
            task.task_id,
            "Branch agentforge/only-in-the-error is not an accepted result.",
            code="publish_rejected",
            result={"acceptance": "failed", "final_verdict": "FAIL", "demo_completed": False},
        )
        assert copy.is_dir()
        assert not (database.parent / "results").exists()
        loaded = task_manager.get_task(task.task_id)
        assert loaded is not None
        assert loaded.status == TaskStatus.FAILED
        assert not loaded.result.get("result_branch")
    finally:
        task_manager.use_memory()


def test_completed_without_a_branch_ref_keeps_the_intake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "source"
    _repo(source)
    copy = Path(import_archive(pack_repository(source)))
    database = tmp_path / "data" / "tasks.sqlite"
    task_manager.bind(str(database))
    try:
        task = task_manager.create_task("missing ref", str(copy))
        branch = published_branch_name(str(task.task_id))
        task_manager.set_result(task.task_id, {"result_branch": branch, "demo_completed": True})
        assert copy.is_dir()
        assert not (database.parent / "results").exists()
        assert task_manager.get_task(task.task_id).status == TaskStatus.COMPLETED
    finally:
        task_manager.use_memory()


def _point(repo: Path, branch: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "update-ref", f"refs/heads/{branch}", "HEAD"],
        check=True,
        capture_output=True,
    )
