"""Repository copies stay inside .agentforge and keep the caller's worktree."""
from __future__ import annotations

import io
import shutil
import subprocess
import tarfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.api.task_manager import task_manager
from src.codebase_archive import CodebaseRejectedError, import_archive, pack_repository
from src.main import app
from src.result_branch import ResultBranchConflictError, install_bundle

_KEY = "test-api-key"


def _repo(path: Path, *, commit: bool = True) -> None:
    path.mkdir()
    (path / "src").mkdir()
    (path / "src" / "keep.py").write_text("value = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "-b", "main"], cwd=path, check=True, capture_output=True)
    if not commit:
        return
    git = ["git", "-c", "user.email=test@local", "-c", "user.name=test", "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "add", "-A"], cwd=path, check=True, capture_output=True)
    subprocess.run([*git, "commit", "-m", "base"], cwd=path, check=True, capture_output=True)


def test_pack_rejects_a_repository_without_head(tmp_path: Path):
    repo = tmp_path / "empty"
    _repo(repo, commit=False)
    with pytest.raises(CodebaseRejectedError, match="no HEAD"):
        pack_repository(repo)


def test_pack_rejects_a_symlink(tmp_path: Path):
    repo = tmp_path / "repo"
    _repo(repo)
    (repo / "src" / "link.py").symlink_to(repo / "src" / "keep.py")
    with pytest.raises(CodebaseRejectedError, match="symlink"):
        pack_repository(repo)


def test_import_rejects_a_path_that_escapes(tmp_path: Path):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        payload = b"outside\n"
        info = tarfile.TarInfo("../outside.txt")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    with pytest.raises(CodebaseRejectedError, match="escapes"):
        import_archive(buffer.getvalue(), root=tmp_path)
    assert not (tmp_path / "outside.txt").exists()


def test_upload_requires_a_key_and_keeps_the_source_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    repo = tmp_path / "repo"
    _repo(repo)
    original = (repo / "src" / "keep.py").read_text(encoding="utf-8")
    head = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr("src.config.settings.API_KEY", "")
    client = TestClient(app)
    denied = client.post(
        "/api/v1/codebases",
        content=pack_repository(repo),
        headers={"Content-Type": "application/gzip"},
    )
    assert denied.status_code == 401

    monkeypatch.setattr("src.config.settings.API_KEY", _KEY)
    monkeypatch.setattr("src.config.settings.DETERMINISTIC_EXECUTOR", True)
    task_manager.bind(str(tmp_path / "tasks.sqlite"))
    created = client.post(
        "/api/v1/codebases",
        content=pack_repository(repo),
        headers={"Content-Type": "application/gzip", "X-API-Key": _KEY},
    )
    assert created.status_code == 201, created.text
    stored: Path | None = Path(created.json()["codebase_path"])
    try:
        assert ".agentforge/intake" in stored.as_posix()
        assert stored != repo
        task = client.post(
            "/api/v1/tasks/",
            headers={"X-API-Key": _KEY},
            json={
                "intent": "Add a ping helper without a model",
                "codebase": {"type": "local_path", "path": str(stored)},
                "options": {
                    "executor": "deterministic",
                    "change": {"path": "src/ping.py", "content": "def ping() -> str:\n    return \"pong\"\n"},
                },
            },
        )
        assert task.status_code == 202, task.text
        task_id = task.json()["task_id"]
        status = {}
        for _ in range(50):
            status = client.get(f"/api/v1/tasks/{task_id}", headers={"X-API-Key": _KEY}).json()
            if status["status"] in {"completed", "failed", "interrupted"}:
                break
            time.sleep(0.05)
        assert status["status"] == "completed", status
        assert status["result"]["demo_completed"] is True
        assert status["result"]["acceptance"] == "not_run"
        assert status["result"]["final_verdict"] is None
        assert "def ping" in status["result"]["code_diff"]
        branch = status["result"]["result_branch"]
        assert branch.startswith("agentforge/")
        shown = subprocess.check_output(["git", "-C", str(stored), "show", f"{branch}:src/ping.py"], text=True)
        assert 'return "pong"' in shown
        assert not (stored / "src" / "ping.py").exists()
        assert (repo / "src" / "keep.py").read_text(encoding="utf-8") == original
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert not (repo / "src" / "ping.py").exists()
        denied_bundle = client.get(f"/api/v1/tasks/{task_id}/bundle")
        assert denied_bundle.status_code == 401
        exported = client.get(f"/api/v1/tasks/{task_id}/bundle", headers={"X-API-Key": _KEY})
        assert exported.status_code == 200, exported.text
        install_bundle(repo, branch, exported.content)
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert not (repo / "src" / "ping.py").exists()
        imported = subprocess.check_output(["git", "-C", str(repo), "show", f"{branch}:src/ping.py"], text=True)
        assert 'return "pong"' in imported
        tree = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], text=True).strip()
        other = subprocess.check_output(
            [
                "git", "-C", str(repo),
                "-c", "user.email=test@local",
                "-c", "user.name=test",
                "-c", "commit.gpgsign=false",
                "commit-tree", tree, "-m", "conflict",
            ],
            text=True,
        ).strip()
        subprocess.run(
            ["git", "-C", str(repo), "update-ref", f"refs/heads/{branch}", other],
            check=True,
            capture_output=True,
        )
        with pytest.raises(ResultBranchConflictError):
            install_bundle(repo, branch, exported.content)
        assert subprocess.check_output(
            ["git", "-C", str(repo), "rev-parse", f"refs/heads/{branch}"],
            text=True,
        ).strip() == other
        assert subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip() == head
        assert not (repo / "src" / "ping.py").exists()
    finally:
        task_manager.use_memory()
        if stored is not None:
            shutil.rmtree(stored, ignore_errors=True)
