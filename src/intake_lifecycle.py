"""Drop a finished task's intake copy without dropping its result branch.

Completed tasks keep a git bundle under ``.agentforge/results``. Failed and
interrupted tasks only remove their own intake token. Anything that is not
``<root>/.agentforge/intake/<32 hex>`` is left alone.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
from pathlib import Path

from src.result_branch import BundleRejectedError, bundle_contains_only, export_bundle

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
) -> None:
    """Release one finished task's copy. A running task is not passed here."""
    token = locate_intake_token(codebase_path, root=root)
    if token is None:
        return
    if status == "completed" and result_branch:
        try:
            payload = export_bundle(token, result_branch)
        except BundleRejectedError:
            logger.warning("Keeping intake copy because the result bundle could not be saved")
            return
        if not _store_bundle(task_id, payload, root=root):
            logger.warning("Keeping intake copy because the result bundle could not be saved")
            return
    _remove_token(token)


def load_task_bundle(
    *,
    task_id: str,
    branch: str,
    codebase_path: str,
    root: Path | None = None,
) -> bytes:
    """Return the saved bundle, or the intake copy when it has not been removed yet."""
    stored = _stored_bundle(task_id, root=root)
    if stored is not None:
        payload = stored.read_bytes()
        if bundle_contains_only(payload, branch):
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


def _store_bundle(task_id: str, payload: bytes, *, root: Path | None) -> bool:
    if not _TASK_ID.fullmatch(task_id) or not payload:
        return False
    base = root or Path.cwd()
    agentforge = base / ".agentforge"
    if agentforge.is_symlink() or not agentforge.is_dir():
        return False
    results = agentforge / "results"
    if results.is_symlink():
        return False
    results.mkdir(exist_ok=True)
    if results.is_symlink() or not results.is_dir():
        return False
    destination = results / f"{task_id}.bundle"
    if destination.is_symlink():
        return False
    temporary = results / f"{task_id}.bundle.tmp"
    if temporary.is_symlink():
        return False
    temporary.write_bytes(payload)
    os.replace(temporary, destination)
    return destination.is_file() and not destination.is_symlink()


def _stored_bundle(task_id: str, *, root: Path | None) -> Path | None:
    if not _TASK_ID.fullmatch(task_id):
        return None
    base = root or Path.cwd()
    path = base / ".agentforge" / "results" / f"{task_id}.bundle"
    if path.is_symlink() or not path.is_file():
        return None
    return path


def _remove_token(token: Path) -> None:
    if token.is_symlink():
        token.unlink()
        return
    shutil.rmtree(token)
