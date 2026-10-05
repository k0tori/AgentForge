"""Objective outcome measures for a produced codebase (批次 6.1).

Everything here is checked against the artefact, not against what the harness
said about it.  That matters: the harness's own verdict is produced by the
system under test, so using it as the outcome measure would be circular.

Four measures, all of them mechanical:

``suite_passes``
    The produced codebase's **own** test suite runs green.  This is the one that
    matters most — it is the difference between "code that looks right" and
    "code that works".
``many_to_many``
    The requested feature is actually present: a ``Relationship`` declared with
    ``link_model=``.  A run can pass its own tests without ever implementing
    what was asked for.
``conventions_ok``
    The project's own convention holds: a module that declares a
    ``Relationship`` must not use ``from __future__ import annotations``.
    ``None`` when nothing declares a relationship — "nothing to check" must not
    read as "checked and fine".
``lint_clean``
    ``ruff check`` reports nothing.
"""

from __future__ import annotations

import ast
from pathlib import Path

from src.tools.code_ops import search_code
from src.tools.test_ops import run_lint, run_tests


def _python_files(root: Path) -> list[Path]:
    return [
        path
        for path in root.rglob("*.py")
        if ".git" not in path.parts
        and "__pycache__" not in path.parts
        and ".pytest_cache" not in path.parts
    ]


def has_many_to_many_relationship(root: Path) -> bool:
    """True if any module declares a ``Relationship`` with ``link_model=``.

    Checked textually on purpose: importing the produced models would execute
    them, and a model that fails to configure at import time is exactly one of
    the failure modes being measured.
    """
    for path in _python_files(root):
        source = path.read_text(encoding="utf-8", errors="replace")
        if "link_model=" in source and "Relationship(" in source:
            return True
    return False


def conventions_holds(root: Path) -> bool | None:
    """Whether modules declaring a ``Relationship`` avoid future annotations.

    Returns ``None`` when no module declares one — there is nothing to check,
    and returning ``True`` there would be a false pass.
    """
    declarers: list[Path] = []
    for path in _python_files(root):
        source = path.read_text(encoding="utf-8", errors="replace")
        if "Relationship(" in source:
            declarers.append(path)

    if not declarers:
        return None

    for path in declarers:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                if any(alias.name == "annotations" for alias in node.names):
                    return False
    return True


def measure_codebase(codebase_path: str) -> dict:
    """Run every objective measure against a produced codebase."""
    root = Path(codebase_path)

    suite = run_tests(codebase_path, allowed_workspace=codebase_path)
    lint = run_lint(codebase_path, allowed_workspace=codebase_path)

    return {
        # What the artefact does when run, not what the harness said it does.
        "suite": {
            "passed": suite["passed"],
            "failed": suite["failed"],
            "exit_code": suite["exit_code"],
            "failed_tests": suite["failed_tests"][:20],
        },
        # No failures AND a normal exit.  exit_code 4 means pytest could not
        # even collect — that is 0 failures, and counting only failures would
        # score it as a pass.
        "suite_passes": suite["failed"] == 0 and suite["exit_code"] == 0,
        "many_to_many": has_many_to_many_relationship(root),
        "conventions_ok": conventions_holds(root),
        "lint": {"issue_count": lint["issue_count"], "exit_code": lint["exit_code"]},
        "lint_clean": lint["issue_count"] == 0,
        "produced_files": sorted(
            str(path.relative_to(root)) for path in _python_files(root)
        ),
    }


def measure_baseline(codebase_path: str) -> dict:
    """The same measures on the untouched fixture, for comparison.

    A baseline that already fails its own suite would make every arm of the
    experiment uninterpretable, so it is checked before any run starts.
    """
    return measure_codebase(codebase_path)


def search_marker(codebase_path: str, pattern: str) -> list[str]:
    """Convenience passthrough for ad-hoc checks during analysis."""
    return search_code(codebase_path, pattern, allowed_workspace=codebase_path)
