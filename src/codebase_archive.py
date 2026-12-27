"""Pack and unpack one git repository without following links out of it.

The CLI and the API both use this. It does not mount a host directory and it
does not run git init.
"""
from __future__ import annotations

import io
import os
import secrets
import shutil
import subprocess
import tarfile
import zlib
from pathlib import Path

from src.harness.publish_guard import SKIP_NAMES, is_sensitive_path

MAX_BYTES = 32 * 1024 * 1024
MAX_GZIP = 8 * 1024 * 1024
MAX_ENTRIES = 20000
_LOCAL_DIRS = (SKIP_NAMES - {".git"}) | {".agentforge"}


class CodebaseRejectedError(ValueError):
    """The archive or directory is not a single existing git repository."""


def pack_repository(root: Path) -> bytes:
    """Tar a real git checkout that already has HEAD. Symlinks are refused."""
    if not root.is_dir() or root.is_symlink():
        raise CodebaseRejectedError("codebase must be a real directory")
    git_dir = root / ".git"
    if not git_dir.is_dir() or git_dir.is_symlink():
        raise CodebaseRejectedError("codebase must contain its own .git directory")
    if _git(root, "rev-parse", "--verify", "HEAD").returncode != 0:
        raise CodebaseRejectedError("repository has no HEAD; refusing to git init or create a baseline")

    buffer = io.BytesIO()
    total = 0
    count = 0
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            current = Path(dirpath)
            git_metadata = current == git_dir or git_dir in current.parents
            if current.is_symlink():
                raise CodebaseRejectedError("refusing to follow a symlink")
            kept: list[str] = []
            for name in dirnames:
                path = current / name
                if not git_metadata and (name in _LOCAL_DIRS or name.startswith(".venv-") or is_sensitive_path(name)):
                    continue
                if path.is_symlink() or not path.is_dir():
                    raise CodebaseRejectedError("refusing to archive a symlink or special file")
                kept.append(name)
            dirnames[:] = kept
            for name in filenames:
                path = current / name
                if not git_metadata and is_sensitive_path(name):
                    continue
                count += 1
                if count > MAX_ENTRIES:
                    raise CodebaseRejectedError("codebase has too many entries")
                if path.is_symlink() or not path.is_file():
                    raise CodebaseRejectedError("refusing to archive a symlink or special file")
                size = path.stat().st_size
                total += size
                if total > MAX_BYTES:
                    raise CodebaseRejectedError("codebase is too large")
                archive.add(path, arcname=path.relative_to(root).as_posix(), recursive=False)
    blob = buffer.getvalue()
    if len(blob) > MAX_GZIP:
        raise CodebaseRejectedError("compressed codebase is too large")
    return blob


def import_archive(payload: bytes, *, root: Path | None = None) -> str:
    """Materialize an archive under ``<root>/.agentforge/intake/<token>``.

    The returned directory is the copy the task may publish into. It is not the
    caller's working tree.
    """
    if not payload or len(payload) > MAX_GZIP:
        raise CodebaseRejectedError("compressed codebase is too large")
    base = (root or Path.cwd()).resolve()
    agentforge = _child_dir(base, ".agentforge")
    intake = _child_dir(agentforge, "intake")
    destination = intake / secrets.token_hex(16)
    if destination.exists() or destination.is_symlink():
        raise CodebaseRejectedError("refusing to write through a symlink")
    destination.mkdir()
    try:
        try:
            _extract(payload, destination)
        except (tarfile.TarError, EOFError, zlib.error, FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
            raise CodebaseRejectedError("invalid or incomplete codebase archive") from exc
        # git would otherwise walk up to the server project's own HEAD.
        if not (destination / ".git").is_dir():
            raise CodebaseRejectedError("codebase must contain its own .git directory")
        top = _git(destination, "rev-parse", "--show-toplevel")
        if top.returncode != 0 or Path(top.stdout.strip()).resolve() != destination.resolve():
            raise CodebaseRejectedError("the archive must be rooted at its own git checkout")
        if _git(destination, "rev-parse", "--verify", "HEAD^{commit}").returncode != 0:
            raise CodebaseRejectedError("repository has no HEAD; refusing to git init or create a baseline")
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
    return str(destination)


def _child_dir(parent: Path, name: str) -> Path:
    if parent.is_symlink() or not parent.is_dir():
        raise CodebaseRejectedError("refusing to write through a symlink")
    child = parent / name
    if child.is_symlink():
        raise CodebaseRejectedError("refusing to write through a symlink")
    child.mkdir(exist_ok=True)
    if child.is_symlink() or not child.is_dir():
        raise CodebaseRejectedError("refusing to write through a symlink")
    return child


def _extract(payload: bytes, destination: Path) -> None:
    total = 0
    count = 0
    try:
        archive = tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz")
    except tarfile.TarError as exc:
        raise CodebaseRejectedError("codebase archive is not a gzip tar") from exc
    with archive:
        for member in archive:
            count += 1
            if count > MAX_ENTRIES:
                raise CodebaseRejectedError("archive has too many entries")
            relative = _member_path(member)
            if member.size < 0 or member.size > MAX_BYTES - total:
                raise CodebaseRejectedError("codebase is too large")
            target = destination.joinpath(*relative.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            handle = archive.extractfile(member)
            if handle is None:
                raise CodebaseRejectedError("archive may only contain directories and regular files")
            data = handle.read(MAX_BYTES + 1)
            total += len(data)
            if total > MAX_BYTES:
                raise CodebaseRejectedError("codebase is too large")
            if target.exists() or target.is_symlink():
                raise CodebaseRejectedError("refusing to write through a symlink")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.parent.is_symlink():
                raise CodebaseRejectedError("refusing to write through a symlink")
            target.write_bytes(data)
    for dirpath, dirnames, filenames in os.walk(destination, followlinks=False):
        for name in [*dirnames, *filenames]:
            if (Path(dirpath) / name).is_symlink():
                raise CodebaseRejectedError("refusing to follow a symlink")


def _member_path(member: tarfile.TarInfo) -> Path:
    name = member.name
    if not name or "\x00" in name or "\\" in name:
        raise CodebaseRejectedError("archive path is invalid")
    relative = Path(name)
    if not relative.parts or relative.anchor or ".." in relative.parts or ":" in name:
        raise CodebaseRejectedError("archive path escapes the codebase")
    if member.issym() or member.islnk() or member.isdev() or member.isfifo():
        raise CodebaseRejectedError("archive may only contain directories and regular files")
    if not member.isdir() and not member.isfile():
        raise CodebaseRejectedError("archive may only contain directories and regular files")
    return relative


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(root), "-c", "core.hooksPath=/dev/null", *args],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
    except FileNotFoundError as exc:
        raise CodebaseRejectedError("git is required to verify HEAD") from exc
    except subprocess.TimeoutExpired as exc:
        raise CodebaseRejectedError("git timed out while verifying HEAD") from exc
