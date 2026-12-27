from __future__ import annotations

from pathlib import Path

from src.harness.safety.hooks import (
    is_secret_file,
    is_within_any_workspace,
    pre_read_hook,
)
from src.tools.registry import registry

READ_PAGE_CHARS = 6000


def _enforce_read_boundary(path: str, allowed_workspace) -> None:
    """Raise PermissionError when `pre_read_hook` rejects the read (缺陷 20)."""
    result = pre_read_hook(path, allowed_workspace)
    if result.exit_code != 0:
        raise PermissionError(result.reason)


def read_file(path: str, allowed_workspace: str | tuple[str, ...] | None = None) -> str:
    """Read a file and return its content as a string.

    Handles binary files gracefully by returning an error message.
    When `allowed_workspace` is given, the resolved path must stay inside it
    (symlinks are resolved, so a link pointing outside is rejected).
    """
    _enforce_read_boundary(path, allowed_workspace)
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"File not found: {path}")
    if not p.is_file():
        raise IsADirectoryError(f"Not a file: {path}")
    try:
        return p.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return f"[Binary file: {path} - cannot read as text]"


def _read_file_page(
    path: str, offset: int = 0, allowed_workspace: str | tuple[str, ...] | None = None,
) -> str:
    """Bound model reads in characters while keeping complete reads for internal callers."""
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("offset must be a non-negative character index")
    content = read_file(path, allowed_workspace=allowed_workspace)
    end = offset + READ_PAGE_CHARS
    page = content[offset:end]
    if end < len(content):
        page += f"\n[File continues. Call read_file on this path with offset={end}.]"
    return page


def list_directory(
    path: str,
    max_depth: int = 3,
    allowed_workspace: str | tuple[str, ...] | None = None,
) -> str:
    """List directory tree up to max_depth levels.

    With `allowed_workspace`, entries whose resolved path leaves the allowed
    roots (e.g. a symlink to a directory outside the workspace) and
    secret-named files are not listed.
    """
    _enforce_read_boundary(path, allowed_workspace)
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if not p.is_dir():
        raise NotADirectoryError(f"Not a directory: {path}")

    lines: list[str] = []

    def _walk(current: Path, prefix: str, depth: int) -> None:
        if depth > max_depth:
            return
        entries = sorted(current.iterdir(), key=lambda x: (x.is_file(), x.name))
        for entry in entries:
            if entry.name.startswith(".") or entry.name in ("__pycache__", "node_modules", ".git"):
                continue
            if allowed_workspace is not None and (
                is_secret_file(entry.name)
                or not is_within_any_workspace(str(entry), allowed_workspace)
            ):
                continue
            connector = "├── " if entry != entries[-1] else "└── "
            lines.append(f"{prefix}{connector}{entry.name}")
            if entry.is_dir():
                extension = "│   " if entry != entries[-1] else "    "
                _walk(entry, prefix + extension, depth + 1)

    lines.append(p.name + "/")
    _walk(p, "", 1)
    return "\n".join(lines)


def write_file(path: str, content: str) -> str:
    """Create or overwrite a file. Returns confirmation message."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return f"Written {len(content)} bytes to {path}"


# Register tools.  Annotations live in src/harness/safety/annotations.py —
# the registry looks them up by name and refuses to register an unannotated tool.
registry.register(
    name="read_file",
    func=_read_file_page,
    description="Read file contents. When a continuation is shown, pass its zero-based character offset.",
)

registry.register(
    name="list_directory",
    func=list_directory,
    description="List directory tree up to max_depth levels.",
)

registry.register(
    name="write_file",
    func=write_file,
    description="Create or overwrite a file with the given content.",
)
