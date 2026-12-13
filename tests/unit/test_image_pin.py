"""Persisted local image id. These tests do not start a container or pull."""
from __future__ import annotations

import io
import subprocess
from pathlib import Path

import pytest

from src.config import Settings
from src.harness.sandbox.errors import SandboxUnavailableError
from src.harness.sandbox.runtime import (
    execute_in_docker,
    image_pin_path,
    pin_configured_image,
    reset_image_pin,
)

ROOT = Path(__file__).resolve().parents[2]
TAG = "agentforge-sandbox:latest"
OLD = "sha256:" + ("a" * 64)
NEW = "sha256:" + ("b" * 64)


@pytest.fixture(autouse=True)
def _pin_dir(monkeypatch, tmp_path: Path):
    reset_image_pin()
    monkeypatch.setattr("src.config.settings.SANDBOX_EXECUTOR_ID", "pin-test")
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE", TAG)
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE_PIN_DIR", str(tmp_path / "image-pins"))
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE_PIN_REFRESH", False)
    yield
    reset_image_pin()


def _write_pin(image_id: str) -> Path:
    path = image_pin_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(image_id + "\n", encoding="utf-8")
    return path


def _install_docker(monkeypatch, present: dict[str, str]) -> list[list[str]]:
    calls: list[list[str]] = []

    def which(name: str) -> str | None:
        return "/usr/bin/docker" if name == "docker" else None

    def run(argv, **kwargs):
        del kwargs
        calls.append(list(argv))
        if len(argv) > 1 and argv[1] == "pull":
            raise AssertionError(argv)
        if argv[1] == "info":
            return subprocess.CompletedProcess(argv, 0, "ok\n", "")
        if argv[1:3] == ["image", "inspect"]:
            image_id = present.get(argv[-1])
            if image_id is None:
                return subprocess.CompletedProcess(argv, 1, "", "missing")
            if "--format" in argv:
                return subprocess.CompletedProcess(argv, 0, image_id + "\n", "")
            return subprocess.CompletedProcess(argv, 0, "{}\n", "")
        if argv[1] == "rm":
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 1, "", "unexpected")

    monkeypatch.setattr("src.harness.sandbox.runtime.shutil.which", which)
    monkeypatch.setattr("src.harness.sandbox.runtime.subprocess.run", run)
    return calls


def _assert_no_pull(calls: list[list[str]]) -> None:
    assert all(len(command) < 2 or command[1] != "pull" for command in calls)


class _Stopped:
    def __init__(self) -> None:
        self.returncode = 0
        self.stdout = io.StringIO("")
        self.stderr = io.StringIO("")

    def poll(self) -> int:
        return 0

    def kill(self) -> None:
        self.returncode = -9


def _install_popen(monkeypatch, calls: list[list[str]]) -> None:
    def popen(argv, **kwargs):
        del kwargs
        calls.append(list(argv))
        return _Stopped()

    monkeypatch.setattr("src.harness.sandbox.runtime.subprocess.Popen", popen)


def test_new_process_reads_the_persisted_pin(monkeypatch):
    path = _write_pin(OLD)
    calls = _install_docker(monkeypatch, {OLD: OLD, NEW: NEW, TAG: NEW})
    reset_image_pin()
    assert pin_configured_image() == OLD
    assert path.read_text(encoding="utf-8").strip() == OLD
    assert calls == [["docker", "image", "inspect", OLD]]
    _assert_no_pull(calls)


def test_restart_keeps_the_old_id_when_the_tag_moves(monkeypatch):
    """The second call is a new process: memory is cleared, the file is not."""
    present = {OLD: OLD, TAG: OLD}
    calls = _install_docker(monkeypatch, present)
    assert pin_configured_image() == OLD
    present.clear()
    present.update({OLD: OLD, NEW: NEW, TAG: NEW})
    calls.clear()
    reset_image_pin()
    assert pin_configured_image() == OLD
    assert image_pin_path().read_text(encoding="utf-8").strip() == OLD
    assert calls == [["docker", "image", "inspect", OLD]]
    _assert_no_pull(calls)


def test_missing_persisted_id_fails_without_pull_or_retag(monkeypatch, tmp_path: Path):
    path = _write_pin(OLD)
    calls = _install_docker(monkeypatch, {NEW: NEW, TAG: NEW})
    assert pin_configured_image() is None
    assert path.read_text(encoding="utf-8").strip() == OLD
    assert calls == [["docker", "image", "inspect", OLD]]
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _install_popen(monkeypatch, calls)
    calls.clear()
    with pytest.raises(SandboxUnavailableError) as caught:
        execute_in_docker(
            ["python", "-m", "pytest", "-v", "--tb=short"],
            workspace=str(workspace),
            timeout=5,
            attempt_id="pin-attempt",
        )
    assert caught.value.code == "sandbox_image_missing"
    assert calls == [["docker", "info"]]
    _assert_no_pull(calls)
    assert all(command[1] != "run" for command in calls)
    assert path.read_text(encoding="utf-8").strip() == OLD


def test_first_start_resolves_the_tag_and_persists_it(monkeypatch):
    calls = _install_docker(monkeypatch, {NEW: NEW, TAG: NEW})
    assert pin_configured_image() == NEW
    assert image_pin_path().read_text(encoding="utf-8").strip() == NEW
    assert calls == [
        ["docker", "info"],
        ["docker", "image", "inspect", TAG],
        ["docker", "image", "inspect", "--format", "{{.Id}}", TAG],
    ]
    _assert_no_pull(calls)


def test_explicit_refresh_adopts_the_new_id(monkeypatch):
    path = _write_pin(OLD)
    calls = _install_docker(monkeypatch, {OLD: OLD, NEW: NEW, TAG: NEW})
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE_PIN_REFRESH", True)
    assert pin_configured_image() == NEW
    assert path.read_text(encoding="utf-8").strip() == NEW
    assert ["docker", "image", "inspect", "--format", "{{.Id}}", TAG] in calls
    assert all(command[1] != "pull" for command in calls)


def test_deleting_the_pin_file_adopts_the_new_id(monkeypatch):
    path = _write_pin(OLD)
    calls = _install_docker(monkeypatch, {OLD: OLD, NEW: NEW, TAG: NEW})
    path.unlink()
    reset_image_pin()
    assert pin_configured_image() == NEW
    assert path.read_text(encoding="utf-8").strip() == NEW
    assert ["docker", "image", "inspect", "--format", "{{.Id}}", TAG] in calls
    _assert_no_pull(calls)


def test_failed_refresh_keeps_the_old_pin(monkeypatch):
    path = _write_pin(OLD)
    calls = _install_docker(monkeypatch, {OLD: OLD})
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE_PIN_REFRESH", True)
    assert pin_configured_image() is None
    assert path.read_text(encoding="utf-8").strip() == OLD
    _assert_no_pull(calls)
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE_PIN_REFRESH", False)
    calls.clear()
    reset_image_pin()
    assert pin_configured_image() == OLD
    assert calls == [["docker", "image", "inspect", OLD]]


def test_executor_ids_do_not_share_a_pin(monkeypatch):
    calls = _install_docker(monkeypatch, {OLD: OLD, NEW: NEW, TAG: NEW})
    monkeypatch.setattr("src.config.settings.SANDBOX_EXECUTOR_ID", "project-a")
    _write_pin(OLD)
    monkeypatch.setattr("src.config.settings.SANDBOX_EXECUTOR_ID", "project-b")
    reset_image_pin()
    assert pin_configured_image() == NEW
    assert image_pin_path().name == "project-b"
    monkeypatch.setattr("src.config.settings.SANDBOX_EXECUTOR_ID", "project-a")
    assert image_pin_path().read_text(encoding="utf-8").strip() == OLD
    calls.clear()
    reset_image_pin()
    assert pin_configured_image() == OLD
    assert calls == [["docker", "image", "inspect", OLD]]


def test_unusable_pin_does_not_resolve_the_tag(monkeypatch):
    path = image_pin_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("latest\n", encoding="utf-8")
    calls = _install_docker(monkeypatch, {NEW: NEW, TAG: NEW})
    assert pin_configured_image() is None
    assert path.read_text(encoding="utf-8") == "latest\n"
    assert calls == []


def test_symlink_pin_does_not_resolve_the_tag(monkeypatch, tmp_path: Path):
    decoy = tmp_path / "elsewhere"
    decoy.write_text(NEW + "\n", encoding="utf-8")
    path = image_pin_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.symlink_to(decoy)
    except OSError:
        pytest.skip("cannot create symlinks on this platform")
    calls = _install_docker(monkeypatch, {NEW: NEW, TAG: NEW})
    assert pin_configured_image() is None
    assert path.is_symlink()
    assert calls == []


def test_execute_uses_the_persisted_id_and_never_pulls(monkeypatch, tmp_path: Path):
    _write_pin(OLD)
    calls = _install_docker(monkeypatch, {OLD: OLD, NEW: NEW, TAG: NEW})
    _install_popen(monkeypatch, calls)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    result = execute_in_docker(
        ["python", "-m", "pytest", "-v", "--tb=short"],
        workspace=str(workspace),
        timeout=5,
        attempt_id="pin-attempt",
    )
    assert result.returncode == 0
    run = next(command for command in calls if command[1] == "run")
    assert run[run.index("--pull") + 1] == "never"
    assert OLD in run
    assert NEW not in run
    assert TAG not in run
    _assert_no_pull(calls)


def test_relative_pin_directory_is_refused(monkeypatch):
    monkeypatch.setattr("src.config.settings.SANDBOX_IMAGE_PIN_DIR", "relative/pins")
    calls = _install_docker(monkeypatch, {NEW: NEW, TAG: NEW})
    with pytest.raises(SandboxUnavailableError):
        pin_configured_image()
    assert calls == []


def test_refresh_switch_accepts_one(monkeypatch):
    monkeypatch.setenv("SANDBOX_IMAGE_PIN_REFRESH", "1")
    assert Settings().SANDBOX_IMAGE_PIN_REFRESH is True
    monkeypatch.setenv("SANDBOX_IMAGE_PIN_REFRESH", "0")
    assert Settings().SANDBOX_IMAGE_PIN_REFRESH is False


def test_compose_keeps_the_pin_on_the_executor_only():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    dockerfile = (ROOT / "Dockerfile.executor").read_text(encoding="utf-8")
    assert Settings.model_fields["SANDBOX_IMAGE_PIN_DIR"].default == "/var/lib/agentforge/image-pins"
    assert Settings.model_fields["SANDBOX_IMAGE_PIN_REFRESH"].default is False
    assert compose.count("executor-image-pins:/var/lib/agentforge/image-pins") == 1
    assert "\n  executor-image-pins:\n" in compose
    assert "SANDBOX_IMAGE_PIN_REFRESH:" not in compose
    assert "SANDBOX_IMAGE_PIN_REFRESH=" not in compose
    assert "SANDBOX_IMAGE_PIN_DIR=/var/lib/agentforge/image-pins" in dockerfile
    assert "SANDBOX_IMAGE_PIN_REFRESH" not in dockerfile
    executor = compose.split("\n  executor:\n", 1)[1].split("\n  api-init:\n", 1)[0]
    api = compose.split("\n  api:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    assert "executor-image-pins:/var/lib/agentforge/image-pins" in executor
    assert "/var/run/docker.sock:/var/run/docker.sock" in executor
    assert "image-pins" not in api
    assert "docker.sock" not in api
    assert "$HOME" not in compose
    assert "/home/" not in compose
