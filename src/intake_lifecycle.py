"""Drop a finished task's intake copy without dropping a result branch.

Tasks that already have a result branch keep a git bundle beside the task
database, at ``<directory of the database>/results/<task-id>.bundle``. The local
default database is ``.agentforge/tasks.sqlite``, so those files stay in
``.agentforge/results``. Compose puts the database on the task volume, and the
bundle goes with it.

``completed`` always tries to save the recorded branch before deleting the
intake. ``failed``, ``interrupted`` and ``cancelled`` do the same when that
recorded branch already exists on this task's own intake copy. A recorded
name that is not on the intake deletes the copy and writes nothing.
``published_branch_name()`` is not a substitute for that name.

When ``result_branch`` is missing, a failed, interrupted or cancelled task
checks only this intake for ``refs/heads/agentforge/<task-id>``. The ref is
exported and the caller records the name before the intake is removed. A
missing ref deletes the intake and writes nothing. An export, save, or
write-back failure leaves the intake in place. Names are not read out of
the task error. Anything that is not ``<root>/.agentforge/intake/<32 hex>``
is left alone.

An uploaded task also gets an origin snapshot (M17): at creation its
intake HEAD is exported as a single-ref bundle to
``results/<task-id>.origin.bundle`` beside the task database, before
execution starts. Terminal settlement deletes the intake as before, but a
retry can rebuild a fresh intake copy at that commit
(``materialize_origin_snapshot``) instead of failing on the missing path.
Direct local paths are not snapshotted — they survive their own task.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path

from src.config import settings
from src.result_branch import (
    MAX_BUNDLE,
    BundleRejectedError,
    bundle_contains_only,
    export_bundle,
    recorded_branch_state,
)

logger = logging.getLogger(__name__)

_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_TASK_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def is_intake_path(path: str) -> bool:
    """Recognize a canonical upload identifier even after settlement removed its files.

    This is for storage keys only. Filesystem operations must use locate_intake_token.
    """
    candidate = Path(path)
    return (
        candidate.parent == Path.cwd().resolve() / ".agentforge" / "intake"
        and _TOKEN.fullmatch(candidate.name) is not None
    )


def settle_intake(
    *,
    task_id: str,
    status: str,
    codebase_path: str,
    result_branch: str | None,
    root: Path | None = None,
    database_path: str | None = None,
    record_result_branch: Callable[[str], bool] | None = None,
) -> None:
    """Release one finished task's copy. A running task is not passed here.

    Saving a bundle does not change the task status. Failure, interruption
    and cancellation stay failure, interruption and cancellation.
    ``record_result_branch`` runs only after the unrecorded ref has been
    stored, and only for a failed, interrupted or cancelled task that had no
    branch name yet.
    """
    token = locate_intake_token(codebase_path, root=root)
    if token is None:
        return
    if result_branch and status in {"completed", "failed", "interrupted", "cancelled"}:
        if status != "completed":
            state = recorded_branch_state(token, result_branch)
            if state == "unknown":
                logger.warning("Keeping intake copy because the result bundle could not be saved")
                return
            if state != "present":
                _remove_token(token)
                return
        try:
            payload = export_bundle(token, result_branch)
        except BundleRejectedError:
            logger.warning("Keeping intake copy because the result bundle could not be saved")
            return
        if not _store_bundle(task_id, payload, database_path=database_path):
            logger.warning("Keeping intake copy because the result bundle could not be saved")
            return
    elif status in {"failed", "interrupted", "cancelled"} and not _recover_unrecorded_branch(
        token,
        task_id,
        database_path=database_path,
        record_result_branch=record_result_branch,
    ):
        return
    _remove_token(token)


def _recover_unrecorded_branch(
    token: Path,
    task_id: str,
    *,
    database_path: str | None,
    record_result_branch: Callable[[str], bool] | None,
) -> bool:
    """Store ``refs/heads/agentforge/<task-id>`` when no name was recorded.

    Returns True when the intake copy should be deleted. False leaves it in
    place. This looks only at ``token``. It does not read an error string and
    does not invent a ref that is not already there.
    """
    from src.harness.workspace import published_branch_name

    expected = published_branch_name(task_id)
    state = recorded_branch_state(token, expected)
    if state == "unknown":
        logger.warning("Keeping intake copy because the result bundle could not be saved")
        return False
    if state != "present":
        return True
    try:
        payload = export_bundle(token, expected)
    except BundleRejectedError:
        logger.warning("Keeping intake copy because the result bundle could not be saved")
        return False
    if not _store_bundle(task_id, payload, database_path=database_path):
        logger.warning("Keeping intake copy because the result bundle could not be saved")
        return False
    try:
        recorded = record_result_branch(expected) if record_result_branch is not None else False
    except Exception:
        logger.warning("Keeping intake copy because the result branch could not be recorded")
        return False
    if recorded is not True:
        logger.warning("Keeping intake copy because the result branch could not be recorded")
        return False
    return True


def load_task_bundle(
    *,
    task_id: str,
    branch: str,
    codebase_path: str,
    root: Path | None = None,
    database_path: str | None = None,
) -> bytes:
    """Return the saved bundle, or the intake copy when it has not been removed yet."""
    stored = _stored_bundle(task_id, database_path=database_path)
    if stored is not None:
        try:
            payload = stored.read_bytes()
        except OSError:
            payload = b""
        if payload and bundle_contains_only(payload, branch):
            return payload
    token = locate_intake_token(codebase_path, root=root)
    if token is None:
        raise BundleRejectedError("result branch is not available")
    return export_bundle(token, branch)


def origin_branch_name(task_id: str) -> str:
    """Branch a task's origin snapshot is exported under and rebuilt from.

    Kept in the ``agentforge/`` namespace so ``export_bundle``'s single-ref
    validation applies unchanged; it lives in a different bundle file
    (``<task-id>.origin.bundle``) than any result branch.
    """
    return f"agentforge/origin-{task_id}"


def save_origin_snapshot(
    task_id: str, codebase_path: str, *, database_path: str | None = None, root: Path | None = None
) -> bool:
    """Store the intake copy's current HEAD beside the task database.

    Only intake copies are snapshotted: a direct local path survives its
    own task, so a retry can reuse it verbatim. The snapshot is taken at
    task creation, before execution starts, and never overwritten once
    stored — a duplicate create for a running task must not move it.
    Returns False (and stores nothing) for non-intake paths, missing
    snapshots destinations, or a repo without HEAD.
    """
    if not _TASK_ID.fullmatch(task_id):
        return False
    destination = _origin_bundle_path(task_id, database_path)
    if destination is None:
        return False
    try:
        if destination.is_file() and not destination.is_symlink():
            return False
    except OSError:
        return False
    token = locate_intake_token(codebase_path, root=root)
    if token is None:
        return False
    branch = origin_branch_name(task_id)
    ref = f"refs/heads/{branch}"
    created_ref = False
    try:
        head = _git_out(token, "rev-parse", "HEAD")
        if not head:
            return False
        if _git(token, "update-ref", ref, head).returncode != 0:
            return False
        created_ref = True
        payload = export_bundle(token, branch)
    except (BundleRejectedError, OSError):
        logger.warning("Origin snapshot could not be taken for task %s", task_id)
        return False
    finally:
        if created_ref:
            _git(token, "update-ref", "-d", ref)
    return _store_bundle_file(destination, payload)


def materialize_origin_snapshot(
    task_id: str, *, database_path: str | None = None, root: Path | None = None
) -> Path | None:
    """Rebuild an intake copy from a task's origin snapshot bundle.

    Creates a fresh ``<root>/.agentforge/intake/<token>`` repository whose
    ``main`` is the snapshotted commit, checked out clean. Returns None
    (leaving no partial token behind) when there is no usable snapshot.
    """
    if not _TASK_ID.fullmatch(task_id):
        return None
    source = _origin_bundle_path(task_id, database_path)
    if source is None:
        return None
    try:
        if source.is_symlink() or not source.is_file():
            return None
        payload = source.read_bytes()
    except OSError:
        return None
    branch = origin_branch_name(task_id)
    if not payload or len(payload) > MAX_BUNDLE or not bundle_contains_only(payload, branch):
        return None
    base = root or Path.cwd()
    intake = base / ".agentforge" / "intake"
    if (base / ".agentforge").is_symlink() or intake.is_symlink():
        return None
    try:
        intake.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    if intake.is_symlink() or not intake.is_dir():
        return None
    token = intake / uuid.uuid4().hex
    bundle_name = ""
    try:
        token.mkdir()
        fd, bundle_name = tempfile.mkstemp(prefix="agentforge-origin-")
        os.close(fd)
        Path(bundle_name).write_bytes(payload)
        if _git(token, "init", "-b", "main").returncode != 0:
            raise BundleRejectedError("could not initialise the rebuilt codebase")
        if _git(token, "fetch", "--no-tags", bundle_name, f"refs/heads/{branch}").returncode != 0:
            raise BundleRejectedError("could not read the origin snapshot")
        tip = _git_out(token, "rev-parse", "FETCH_HEAD")
        if not tip or _git(token, "update-ref", "refs/heads/main", tip).returncode != 0:
            raise BundleRejectedError("could not record the origin snapshot")
        if _git(token, "checkout", "-f", "main").returncode != 0:
            raise BundleRejectedError("could not check out the origin snapshot")
        if _git_out(token, "rev-parse", "HEAD") != tip:
            raise BundleRejectedError("rebuilt codebase does not match the origin snapshot")
    except (BundleRejectedError, OSError, subprocess.TimeoutExpired):
        logger.warning("Origin snapshot for task %s could not be rebuilt", task_id)
        try:
            _remove_token(token)
        except OSError:
            pass
        return None
    finally:
        if bundle_name:
            Path(bundle_name).unlink(missing_ok=True)
    return token.resolve()


def discard_rebuilt_intake(path: Path) -> None:
    """Roll back a fresh retry copy if the new task row could not be created."""
    token = locate_intake_token(str(path))
    if token is not None:
        _remove_token(token)


def delete_task_artifacts(
    task_id: str,
    codebase_path: str,
    *,
    database_path: str | None = None,
    root: Path | None = None,
) -> None:
    """Remove a deleted task's local files: both bundles and its intake.

    Order matters to the caller (task row goes last): raising here leaves
    the row in place so the deletion can be retried. A symlinked results
    directory aborts the whole deletion — following it would remove files
    from wherever it points. A symlinked bundle *file* is unlinked itself,
    never followed. Only this task's own intake token is removed.
    """
    if not _TASK_ID.fullmatch(task_id):
        raise OSError(f"refusing to delete artifacts for malformed task id {task_id!r}")
    results = _results_dir(database_path)
    if results is None:
        raise OSError("results directory is not available; refusing to delete a task")
    for suffix in (".bundle", ".origin.bundle"):
        (results / f"{task_id}{suffix}").unlink(missing_ok=True)
    token = locate_intake_token(codebase_path, root=root)
    if token is not None:
        _remove_token(token)


def results_directory(database_path: str | None = None) -> Path | None:
    """The directory holding result/origin bundles for a task database.

    ``None`` when it cannot be trusted (symlinked) or cannot be resolved;
    callers that delete files must treat ``None`` as "touch nothing".
    """
    return _results_dir(database_path)


def _origin_bundle_path(task_id: str, database_path: str | None) -> Path | None:
    if not _TASK_ID.fullmatch(task_id):
        return None
    results = _results_dir(database_path)
    if results is None:
        return None
    return results / f"{task_id}.origin.bundle"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), "-c", "core.hooksPath=/dev/null", *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except (FileNotFoundError, OSError):
        return subprocess.CompletedProcess([], 1, "", "")


def _git_out(repo: Path, *args: str) -> str:
    completed = _git(repo, *args)
    return completed.stdout.strip() if completed.returncode == 0 else ""


def locate_intake_token(path: str, *, root: Path | None = None) -> Path | None:
    """Return the intake directory only when it is exactly one token under intake."""
    if not path or "\x00" in path:
        return None
    base = root or Path.cwd()
    intake = base / ".agentforge" / "intake"
    if intake.is_symlink() or not intake.is_dir():
        return None
    candidate = Path(path)
    if not candidate.is_absolute():
        candidate = base / candidate
    if candidate.is_symlink() or not candidate.is_dir():
        return None
    walking = Path(candidate.anchor)
    for part in candidate.parts[1:]:
        walking = walking / part
        if walking.is_symlink():
            return None
    try:
        relative = candidate.resolve().relative_to(intake.resolve())
    except ValueError:
        return None
    if len(relative.parts) != 1 or not _TOKEN.fullmatch(relative.parts[0]):
        return None
    return candidate


def _store_bundle(task_id: str, payload: bytes, *, database_path: str | None) -> bool:
    destination = _bundle_path(task_id, database_path)
    if destination is None:
        return False
    return _store_bundle_file(destination, payload)


def _store_bundle_file(destination: Path, payload: bytes) -> bool:
    if not payload:
        return False
    cap = int(settings.RESULT_BUNDLE_MAX_FILE_BYTES or 0)
    if cap > 0 and len(payload) > cap:
        # Refused at the single storage choke point used by both result
        # bundles (settlement) and origin snapshots (creation). Callers
        # treat False as "not stored": settlement keeps the intake copy
        # on disk for inspection, and a missing origin snapshot simply
        # makes a later retry fall back to 409.
        logger.warning(
            "Bundle %s is %d bytes, over the %d-byte per-file cap; not stored",
            destination.name, len(payload), cap,
        )
        return False
    results = destination.parent
    temporary = results / f"{destination.name}.tmp"
    try:
        if results.is_symlink() or temporary.is_symlink() or destination.is_symlink():
            return False
        results.mkdir(exist_ok=True)
        if results.is_symlink() or not results.is_dir():
            return False
        if temporary.is_symlink() or destination.is_symlink():
            return False
        temporary.write_bytes(payload)
        os.replace(temporary, destination)
    except OSError:
        logger.warning("Result bundle could not be written beside the task database")
        return False
    try:
        return destination.is_file() and not destination.is_symlink()
    except OSError:
        return False


def _stored_bundle(task_id: str, *, database_path: str | None) -> Path | None:
    path = _bundle_path(task_id, database_path)
    if path is None:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
    except OSError:
        return None
    return path


def _bundle_path(task_id: str, database_path: str | None) -> Path | None:
    if not _TASK_ID.fullmatch(task_id):
        return None
    results = _results_dir(database_path)
    if results is None:
        return None
    return results / f"{task_id}.bundle"


def _results_dir(database_path: str | None) -> Path | None:
    location = _task_database(database_path)
    if location is None:
        return None
    parent = Path(location).parent
    try:
        if parent.is_symlink() or not parent.is_dir():
            return None
        results = parent / "results"
        if results.is_symlink():
            return None
    except OSError:
        return None
    return results


def _task_database(explicit: str | None) -> str | None:
    """Use the caller's database. An omitted path follows the bound store, then settings."""
    if explicit is not None:
        cleaned = explicit.strip()
        if not cleaned or "\x00" in cleaned:
            return None
        return cleaned
    from src.api.task_manager import task_manager
    from src.config import settings

    bound = task_manager.database_path
    if bound and bound.strip() and "\x00" not in bound:
        return bound
    configured = settings.TASK_DB_PATH.strip()
    if not configured or "\x00" in configured:
        return None
    return configured


def _remove_token(token: Path) -> None:
    if token.is_symlink():
        token.unlink()
        return

    def _writable_retry(func, path: str, _exc_info: object) -> None:
        # Git object files are read-only; Windows refuses to unlink those
        # (WinError 5) where POSIX only needs a writable directory.
        try:
            os.chmod(path, 0o700)
        except OSError:
            return
        func(path)

    shutil.rmtree(token, onerror=_writable_retry)
