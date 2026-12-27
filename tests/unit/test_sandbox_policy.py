"""Policy checks for the sandbox command. These do not start a container."""
from __future__ import annotations

from pathlib import Path

import pytest

from src.config import Settings
from src.harness.sandbox.errors import SandboxUnavailableError
from src.harness.sandbox.policy import (
    assert_workspace_mountable,
    build_docker_run,
    checked_image_digest,
    checked_sandbox_tag,
)
from src.tools.test_ops import run_tests


@pytest.fixture(autouse=True)
def _executor_id(monkeypatch):
    monkeypatch.setattr("src.config.settings.SANDBOX_EXECUTOR_ID", "policy-test")


def test_default_mode_is_docker():
    assert Settings.model_fields["SANDBOX_MODE"].default == "docker"


def test_run_command_has_no_socket_or_host_secrets(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("src.config.settings.SANDBOX_EXECUTOR_ID", "policy-test")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "super-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "also-secret")
    command = build_docker_run(
        str(tmp_path),
        ["python", "-m", "pytest", "-v", "--tb=short"],
        name="agentforge-sbx-policy",
        attempt_id="generate-task-abc",
    )
    rendered = " ".join(command)
    assert "docker.sock" not in rendered
    assert "super-secret" not in rendered
    assert "also-secret" not in rendered
    assert "DEEPSEEK_API_KEY" not in command
    assert command[command.index("--network") + 1] == "none"
    assert command[command.index("--pull") + 1] == "never"
    assert "ALL" in command
    assert "--privileged" not in command
    assert command[command.index("-v") + 1].endswith(":/workspace:rw")
    assert command[command.index("python") :] == ["python", "-m", "pytest", "-v", "--tb=short"]
    assert "agentforge.managed=1" in command
    assert "agentforge.executor=policy-test" in command


def test_image_pin_accepts_only_a_local_digest(tmp_path: Path):
    digest = "sha256:" + ("ab" * 32)
    command = build_docker_run(
        str(tmp_path),
        ["python", "-m", "pytest", "-v", "--tb=short"],
        name="agentforge-sbx-policy",
        attempt_id="policy-task",
        image=digest,
    )
    assert command[command.index("python") - 1] == digest
    assert checked_image_digest(digest) == digest
    with pytest.raises(SandboxUnavailableError):
        checked_image_digest("agentforge-sandbox:latest")
    with pytest.raises(SandboxUnavailableError):
        checked_image_digest("sha256:" + ("AB" * 32))
    with pytest.raises(SandboxUnavailableError):
        checked_sandbox_tag("repo/app@sha256:" + ("ab" * 32))
    with pytest.raises(SandboxUnavailableError):
        build_docker_run(
            str(tmp_path),
            ["python", "-m", "pytest", "-v", "--tb=short"],
            name="agentforge-sbx-policy",
            attempt_id="policy-task",
            image="alpine@" + digest,
        )


def test_python_c_and_shell_are_rejected(tmp_path: Path):
    with pytest.raises(SandboxUnavailableError):
        build_docker_run(str(tmp_path), ["python", "-c", "print(1)"], name="agentforge-sbx-policy", attempt_id="abc")
    with pytest.raises(SandboxUnavailableError):
        build_docker_run(str(tmp_path), ["bash", "-lc", "id"], name="agentforge-sbx-policy", attempt_id="abc")


def test_refuses_system_mounts():
    with pytest.raises(SandboxUnavailableError):
        assert_workspace_mountable("/")
    with pytest.raises(SandboxUnavailableError):
        assert_workspace_mountable("/var/run")


def test_docker_mode_does_not_fall_back_to_the_host(monkeypatch, tmp_path: Path):
    monkeypatch.setattr("src.tools.test_ops.settings.SANDBOX_MODE", "docker")
    monkeypatch.setattr("src.harness.sandbox.runtime.docker_ready", lambda: False)

    def host_run(*_args, **_kwargs):
        raise AssertionError("untrusted command ran on the host")

    monkeypatch.setattr("src.tools.test_ops.subprocess.run", host_run)
    monkeypatch.setattr("src.tools.test_ops.subprocess.Popen", host_run)
    with pytest.raises(SandboxUnavailableError):
        run_tests(str(tmp_path), allowed_workspace=str(tmp_path))
