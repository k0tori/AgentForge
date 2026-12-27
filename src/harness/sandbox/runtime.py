"""Run one command in a short-lived container and always remove it.

The API process does not call these Docker helpers. The executor process does.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import stat
import subprocess
import threading
import time
import uuid
from pathlib import Path

from src.harness.deadline import DeadlineExceededError, deadline_exceeded
from src.harness.sandbox.errors import SandboxUnavailableError
from src.harness.sandbox.policy import build_docker_run
from src.harness.sandbox.protocol import MAX_OUTPUT_BYTES, MAX_RESPONSE_BYTES

logger = logging.getLogger(__name__)

_HOST_WARNING_EMITTED = False
last_sandbox_block_reason = ""

_HARDENED_BLOCK = (
    "The API process can reach the Docker socket, so this deployment is not hardened. "
    "Generated code was not executed and was not run on the host."
)


class CommandResult:
    """Subset of subprocess.CompletedProcess used by the tool runners."""

    def __init__(self, returncode: int, stdout: str, stderr: str, truncated: bool = False) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.truncated = truncated


def warn_host_mode_once() -> None:
    """Host mode is an explicit opt-in. Say so every process, not on every command."""
    global _HOST_WARNING_EMITTED
    if _HOST_WARNING_EMITTED:
        return
    _HOST_WARNING_EMITTED = True
    logger.warning(
        "SANDBOX_MODE=host runs generated code, pytest, and ruff in this process's "
        "environment. They can read this machine's files and environment. "
        "Use SANDBOX_MODE=docker unless you are doing local development."
    )


def api_can_reach_docker_socket() -> bool:
    """True when this process can use the host Docker daemon.

    A mounted socket that answers a connect, a working docker CLI, or DOCKER_HOST
    all count. Existence without permission does not: that process cannot use it.
    """
    if os.environ.get("DOCKER_HOST", "").strip():
        return True
    sock_path = Path("/var/run/docker.sock")
    if sock_path.exists():
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(1)
        try:
            probe.connect(str(sock_path))
        except OSError:
            return False
        probe.close()
        return True
    docker = shutil.which("docker")
    if docker is None:
        return False
    try:
        completed = subprocess.run(
            [docker, "info"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


def local_docker_ready() -> bool:
    """True when this process's docker CLI can talk to a daemon. Executor only."""
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "info"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


_pinned_image: str | None = None
_pin_attempted = False

_MISSING_IMAGE = (
    "The sandbox image is not present locally. "
    "Build it with `docker compose build sandbox` or `docker compose up --build`. "
    "Nothing was pulled and nothing ran on the host."
)


def reset_image_pin() -> None:
    """Forget the in-memory pin. This does not delete the persisted pin file."""
    global _pinned_image, _pin_attempted
    _pinned_image = None
    _pin_attempted = False


def image_pin_path(executor_id: str | None = None) -> Path:
    """One regular file per installation id. Two ids never share a pin."""
    from src.config import settings
    from src.harness.sandbox.policy import checked_executor_id

    directory = Path(settings.SANDBOX_IMAGE_PIN_DIR)
    if not directory.is_absolute():
        raise SandboxUnavailableError("SANDBOX_IMAGE_PIN_DIR must be an absolute path")
    return directory / checked_executor_id(executor_id)


def image_pin_refresh_requested() -> bool:
    """True only when this process was started with the explicit refresh switch."""
    from src.config import settings

    return settings.SANDBOX_IMAGE_PIN_REFRESH is True


def _read_persisted_pin(path: Path) -> tuple[str, str | None]:
    """Return absent, invalid, or ok plus the local image id. Do not follow links."""
    from src.harness.sandbox.policy import checked_image_digest

    if path.is_symlink():
        return "invalid", None
    try:
        # O_NOFOLLOW does not exist on Windows; the executor runs on Linux
        # in production, but this code must at least import/run on a Windows
        # dev machine, where the is_symlink() check above carries the
        # refusal instead of the open flag.
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return "absent", None
    except OSError:
        return "invalid", None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return "invalid", None
        blob = os.read(descriptor, 257)
    except OSError:
        return "invalid", None
    finally:
        os.close(descriptor)
    if len(blob) > 256:
        return "invalid", None
    try:
        text = blob.decode("utf-8").strip()
    except UnicodeError:
        return "invalid", None
    try:
        return "ok", checked_image_digest(text)
    except SandboxUnavailableError:
        return "invalid", None


def _write_persisted_pin(path: Path, image_id: str) -> None:
    """Replace this installation's pin. A symlink is left untouched."""
    directory = path.parent
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SandboxUnavailableError(f"Cannot create the sandbox image pin directory: {directory}") from exc
    if directory.is_symlink() or path.is_symlink():
        raise SandboxUnavailableError("Refusing to write the sandbox image pin through a symlink")
    temporary = directory / f".{path.name}.tmp"
    payload = (image_id + "\n").encode("utf-8")
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o644,
        )
    except OSError as exc:
        raise SandboxUnavailableError(f"Cannot persist the sandbox image pin: {path}") from exc
    try:
        os.write(descriptor, payload)
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o644)
    except OSError as exc:
        raise SandboxUnavailableError(f"Cannot persist the sandbox image pin: {path}") from exc
    finally:
        os.close(descriptor)
    try:
        os.replace(temporary, path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise SandboxUnavailableError(f"Cannot persist the sandbox image pin: {path}") from exc


def _resolve_and_persist(path: Path) -> str | None:
    """Inspect the current tag once and store its local image id. This does not pull."""
    global _pinned_image
    from src.harness.sandbox.policy import checked_image_digest, checked_sandbox_tag

    tag = checked_sandbox_tag()
    if not local_docker_ready() or not local_image_present(tag):
        logger.info("Sandbox image is not present locally; it was not pulled")
        return None
    probe = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", tag],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    image_id = (probe.stdout or "").strip()
    if probe.returncode != 0:
        logger.info("Sandbox image is not present locally; it was not pulled")
        return None
    pinned = checked_image_digest(image_id)
    logger.info("Resolved sandbox image tag %s", pinned[:19])
    _write_persisted_pin(path, pinned)
    _pinned_image = pinned
    logger.info("Pinned sandbox image %s", _pinned_image[:19])
    return _pinned_image


def pin_configured_image() -> str | None:
    """Use the persisted local image id, or create it when this installation has none.

    A new process reads the pin file. It does not inspect SANDBOX_IMAGE while
    that id is still local, even if the tag now points somewhere else. Delete
    the file, or set SANDBOX_IMAGE_PIN_REFRESH, to adopt a new id on purpose.
    A missing id fails closed. This does not pull.
    """
    global _pinned_image, _pin_attempted

    _pin_attempted = True
    _pinned_image = None
    path = image_pin_path()
    if image_pin_refresh_requested():
        logger.info("Refreshing persisted sandbox image pin from the current tag")
        return _resolve_and_persist(path)
    state, stored = _read_persisted_pin(path)
    if state == "invalid":
        logger.info(
            "Persisted sandbox image pin is unusable; the current tag was not resolved and it was not pulled"
        )
        return None
    if state == "ok" and stored is not None:
        if local_image_present(stored):
            _pinned_image = stored
            logger.info("Reusing persisted sandbox image %s", _pinned_image[:19])
            return _pinned_image
        logger.info(
            "Persisted sandbox image %s is not present locally; "
            "the current tag was not resolved and it was not pulled",
            stored[:19],
        )
        return None
    return _resolve_and_persist(path)


def image_is_pinned() -> bool:
    return _pinned_image is not None and local_image_present(_pinned_image)


def local_image_present(image: str) -> bool:
    """True when the image is already local. This does not pull. Executor only."""
    if shutil.which("docker") is None:
        return False
    try:
        probe = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def docker_ready() -> bool:
    """API-side check. False when this process can drive Docker or the executor is down."""
    global last_sandbox_block_reason
    last_sandbox_block_reason = ""
    if api_can_reach_docker_socket():
        last_sandbox_block_reason = _HARDENED_BLOCK
        return False
    from src.harness.sandbox.client import ping

    try:
        status = ping()
    except (OSError, SandboxUnavailableError, DeadlineExceededError):
        return False
    return bool(status.get("ok"))


def image_present(image: str) -> bool:
    """API-side check. The executor reports its own configured image. The client does not choose one."""
    from src.harness.sandbox.client import ping

    try:
        status = ping()
    except (OSError, SandboxUnavailableError, DeadlineExceededError):
        return False
    return bool(status.get("ok")) and bool(status.get("image_present")) and status.get("image") == image


# Retain a small tail for the pytest summary, but still stop a command
# flooding either stream. The memory bound is independent of this ceiling.
_STREAM_CEILING = 1024 * 1024


def _drain(pipe, tail: bytearray, limit: int, truncated: threading.Event, overflow: threading.Event) -> None:
    seen = 0
    try:
        while True:
            chunk = pipe.read(4096)
            if not chunk:
                return
            seen += len(chunk)
            tail.extend(chunk)
            if len(tail) > limit:
                del tail[:len(tail) - limit]
                truncated.set()
            if seen > _STREAM_CEILING:
                overflow.set()
                return
    finally:
        pipe.close()


def _output_text(tail: bytearray, truncated: threading.Event) -> str:
    """Keep both escaped streams inside the fixed JSON response frame."""
    text = tail.decode("utf-8", errors="replace")
    while len(json.dumps(text, ensure_ascii=True)) > (MAX_RESPONSE_BYTES - 256) // 2:
        truncated.set()
        text = text[len(text) // 2:]
    return text


def execute_in_docker(
    argv: list[str],
    *,
    workspace: str,
    timeout: int,
    attempt_id: str,
    cancel_event: threading.Event | None = None,
    max_output: int = MAX_OUTPUT_BYTES,
) -> CommandResult:
    """Run argv in a new container. Raise if Docker cannot run it. Do not fall back to the host."""
    if not local_docker_ready():
        raise SandboxUnavailableError(
            "SANDBOX_MODE=docker but the Docker daemon is not reachable from the executor. "
            "Generated code was not executed."
        )
    if not _pin_attempted:
        pin_configured_image()
    if _pinned_image is None or not local_image_present(_pinned_image):
        raise SandboxUnavailableError(_MISSING_IMAGE, code="sandbox_image_missing")
    name = f"agentforge-sbx-{uuid.uuid4().hex[:12]}"
    command = build_docker_run(workspace, argv, name=name, attempt_id=attempt_id, image=_pinned_image)
    logger.info("Starting sandbox container")
    limit = max(0, min(max_output, MAX_OUTPUT_BYTES))
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout_tail = bytearray()
    stderr_tail = bytearray()
    truncated = threading.Event()
    overflow = threading.Event()
    readers = [
        threading.Thread(target=_drain, args=(stream, tail, limit, truncated, overflow), daemon=True)
        for stream, tail in ((process.stdout, stdout_tail), (process.stderr, stderr_tail))
    ]
    for reader in readers:
        reader.start()
    started = time.monotonic()
    timed_out = False
    cancelled = False
    try:
        while process.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                process.kill()
                break
            if overflow.is_set():
                process.kill()
                break
            if deadline_exceeded() or time.monotonic() - started > timeout:
                timed_out = not (cancel_event is not None and cancel_event.is_set())
                process.kill()
                break
            time.sleep(0.2)
        if process.poll() is None:
            process.wait(timeout=5)
        for reader in readers:
            reader.join(timeout=5)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, text=True, timeout=30, check=False)
    stdout = _output_text(stdout_tail, truncated)
    stderr = _output_text(stderr_tail, truncated)
    if cancelled:
        raise SandboxUnavailableError("Sandbox client disconnected. The container was removed.")
    if timed_out:
        if deadline_exceeded():
            raise DeadlineExceededError("PGE deadline exceeded while a sandbox container was running")
        raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr)
    if process.returncode == 125 or "Cannot connect to the Docker daemon" in stderr:
        raise SandboxUnavailableError("Docker failed to start the sandbox")
    if overflow.is_set():
        return CommandResult(1, stdout, "Sandbox output exceeded the per-stream byte limit.", truncated=True)
    return CommandResult(process.returncode or 0, stdout, stderr, truncated=truncated.is_set())


def reap_instance_containers(instance_id: str) -> None:
    """Remove sandbox containers labeled with this installation id only.

    The id is the executor's own SANDBOX_EXECUTOR_ID. A client request cannot
    select it. Containers that were still running lose their result; that is a
    failure, not a host fallback. Other installation ids are left alone.
    """
    from src.harness.sandbox.policy import checked_executor_id

    token = checked_executor_id(instance_id)
    if shutil.which("docker") is None:
        return
    listed = subprocess.run(
        [
            "docker",
            "ps",
            "-aq",
            "--filter",
            "label=agentforge.managed=1",
            "--filter",
            f"label=agentforge.executor={token}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ids = [line for line in listed.stdout.splitlines() if line.strip()]
    if not ids:
        return
    subprocess.run(["docker", "rm", "-f", *ids], capture_output=True, text=True, timeout=30, check=False)


def cleanup_attempt(attempt_id: str) -> None:
    """The API must not delete containers by an attempt id it chooses."""
    del attempt_id
