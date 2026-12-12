from __future__ import annotations

import re
from pathlib import Path

from src.harness.safety.hooks import (
    is_secret_file,
    is_within_any_workspace,
    pre_read_hook,
)
from src.tools.registry import registry


def search_code(
    path: str,
    pattern: str,
    file_glob: str = "*.py",
    allowed_workspace: str | tuple[str, ...] | None = None,
) -> str:
    """Search for a regex pattern in files matching the glob. Returns matching lines with context.

    With `allowed_workspace`, the search root must resolve inside it and
    files whose resolved path leaves it (symlink escape) or whose name is a
    secret-file pattern are skipped rather than read.
    """
    boundary = pre_read_hook(path, allowed_workspace)
    if boundary.exit_code != 0:
        raise PermissionError(boundary.reason)
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {path}")

    regex = re.compile(pattern)
    results: list[str] = []
    max_matches = 50

    files = p.rglob(file_glob) if p.is_dir() else [p]
    for filepath in files:
        if filepath.name.startswith(".") or "__pycache__" in str(filepath):
            continue
        if is_secret_file(filepath.name):
            continue
        if allowed_workspace is not None and not is_within_any_workspace(
            str(filepath), allowed_workspace
        ):
            continue
        try:
            lines = filepath.read_text(encoding="utf-8").splitlines()
        except (UnicodeDecodeError, PermissionError):
            continue

        for i, line in enumerate(lines, 1):
            if regex.search(line):
                rel = filepath.relative_to(p) if p.is_dir() else filepath.name
                results.append(f"{rel}:{i}: {line.strip()}")
                if len(results) >= max_matches:
                    results.append(f"... (stopped at {max_matches} matches)")
                    return "\n".join(results)

    if not results:
        return f"No matches found for pattern '{pattern}' in {path}"
    return "\n".join(results)


registry.register(
    name="search_code",
    func=search_code,
    description="Search for a regex pattern in code files. Returns matching lines with file and line number.",
)
