from __future__ import annotations

from typing import TypedDict


class ToolAnnotation(TypedDict):
    readOnlyHint: bool
    destructiveHint: bool
    idempotentHint: bool
    openWorldHint: bool


# Exact annotations from design document section 5.2
#
# **This table is the single source of truth.**  `ToolRegistry.register()` looks
# annotations up here by name and refuses to register a tool that has no entry —
# it no longer accepts an `annotations=` argument.  Before 2026-10-05 each tool
# module passed its own copy while Rule of Two validated against this one; two
# sources of truth for a safety input is one too many.
TOOL_ANNOTATIONS: dict[str, ToolAnnotation] = {
    "read_file": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "list_directory": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "search_code": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "write_file": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    # NOT read-only, measured rather than assumed: `pytest` writes `.pytest_cache/`
    # and `__pycache__/` into the workspace it runs in.  2026-10-05 experiment —
    # a temp dir holding one test file and one module gained 7 files after a run.
    # (缺陷 7 claimed these tools "不修改文件"; that was wrong for run_tests and
    # right for run_lint, so only run_lint was changed.)
    "run_tests": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    # Read-only, also measured: `ruff check` creates nothing.
    "run_lint": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "retrieval_search": {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
}


def get_annotation(tool_name: str) -> ToolAnnotation | None:
    """Get annotation for a tool by name."""
    return TOOL_ANNOTATIONS.get(tool_name)
