"""Drop a finished task's intake copy without dropping a recorded result branch.

Tasks that already have a result branch keep a git bundle beside the task
database, at ``<directory of the database>/results/<task-id>.bundle``. The local
default database is ``.agentforge/tasks.sqlite``, so those files stay in
``.agentforge/results``. Compose puts the database on the task volume, and the
bundle goes with it.

``completed`` always tries to save the recorded branch before deleting the
intake. ``failed`` and ``interrupted`` do the same only when that recorded
branch already exists on this task's own intake copy. A missing recorded
branch, or no ``result_branch`` at all, deletes the intake and writes nothing.
An export or save failure leaves the intake in place. The expected name from
``published_branch_name()`` is not used unless it was actually recorded.
Anything that is not ``<root>/.agentforge/intake/<32 hex>`` is left alone.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path

from src.result_branch import BundleRejectedError, bundle_contains_only, export_bundle, recorded_branch_state

logger = logging.getLogger(__name__)

_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_TASK_ID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def settle_intake(
    *,
    task_id: str,
    status: str,
    codebase_path: str,
    result_branch: str | None,
    root: Path | None = None,
    database_path: str | None = None,
) -> None:
    """Release one finished task's copy. A running task is not passed here.

    Saving a bundle does not change the task status. Failure and interruption
    stay failure and interruption.
    """
    token = locate_intake_token(codebase_path, root=root)
    if token is None:
        return
    if result_branch and status in {"completed", "failed", "interrupted"}:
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
    _remove_token(token)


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
    if not payload:
        return False
    destination = _bundle_path(task_id, database_path)
    if destination is None:
        return False
    results = destination.parent
    temporary = results / f"{task_id}.bundle.tmp"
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
    shutil.rmtree(token)
