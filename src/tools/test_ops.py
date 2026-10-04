from __future__ import annotations

import re
import subprocess
from pathlib import Path

from src.harness.safety.hooks import is_within_workspace
from src.tools.registry import registry

# Truncation limits for tool output
MAX_TEST_OUTPUT_CHARS = 3000
MAX_LINT_ISSUES = 50


def _validate_path(path: str, allowed_workspace: str | None) -> None:
    """Validate path exists and is within the allowed workspace."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if allowed_workspace and not is_within_workspace(path, allowed_workspace):
        raise PermissionError(
            f"Path '{path}' is outside allowed workspace: '{allowed_workspace}'"
        )


def run_tests(path: str, test_file: str | None = None, allowed_workspace: str | None = None) -> dict:
    """Execute pytest in the given directory. Returns pass/fail counts and output."""
    _validate_path(path, allowed_workspace)
    p = Path(path)

    cmd = ["python", "-m", "pytest", "-v", "--tb=short"]
    if test_file:
        cmd.append(test_file)

    try:
        result = subprocess.run(
            cmd,
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=120,
        )
        output = result.stdout + result.stderr

        # Parse pytest summary line (more robust than counting occurrences)
        # Examples: "5 passed, 2 failed", "5 passed", "2 failed, 1 error"
        passed = 0
        failed = 0

        # Try to parse the summary line first
        summary_match = re.search(r'(\d+)\s+passed', output)
        if summary_match:
            passed = int(summary_match.group(1))

        summary_match = re.search(r'(\d+)\s+failed', output)
        if summary_match:
            failed = int(summary_match.group(1))

        # Fallback to counting if no summary found
        if passed == 0 and failed == 0:
            passed = output.count(" PASSED")
            failed = output.count(" FAILED")

        return {
            "passed": passed,
            "failed": failed,
            "exit_code": result.returncode,
            # Which tests failed, by node id.  Without these the Evaluator can only
            # say "1 test failed" and the Generator gets unactionable feedback —
            # exactly what happened on 2026-10-04, where the Evaluator correctly
            # guessed the culprit but could not name it.
            "failed_tests": _parse_failed_tests(output),
            "output": output[-MAX_TEST_OUTPUT_CHARS:],
        }
    except subprocess.TimeoutExpired:
        return {
            "passed": 0,
            "failed": 0,
            "exit_code": -1,
            "failed_tests": [],
            "output": "Test execution timed out (120s)",
        }


def _parse_failed_tests(output: str, limit: int = 20) -> list[str]:
    """Extract failing test node ids from pytest's ``-v`` output.

    pytest prints them as ``FAILED path::test_name - reason`` in the short test
    summary, and ``ERROR path::test_name`` for collection/setup errors.
    """
    found: list[str] = []
    for match in re.finditer(r"^(?:FAILED|ERROR)\s+(\S+)", output, re.MULTILINE):
        node_id = match.group(1)
        if node_id not in found:
            found.append(node_id)
        if len(found) >= limit:
            break
    return found


def run_lint(path: str, allowed_workspace: str | None = None) -> dict:
    """Execute ruff check in the given directory. Returns issues list."""
    _validate_path(path, allowed_workspace)
    p = Path(path)

    try:
        result = subprocess.run(
            ["python", "-m", "ruff", "check", "--output-format=text", "."],
            cwd=str(p),
            capture_output=True,
            text=True,
            timeout=30,
        )
        issues = [line for line in result.stdout.splitlines() if line.strip()]
        return {
            "issues": issues[:MAX_LINT_ISSUES],
            "exit_code": result.returncode,
            "issue_count": len(issues),
        }
    except subprocess.TimeoutExpired:
        return {"issues": ["Lint timed out (30s)"], "exit_code": -1, "issue_count": 0}


registry.register(
    name="run_tests",
    func=run_tests,
    description="Execute pytest in the given directory. Returns pass/fail counts and output.",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)

registry.register(
    name="run_lint",
    func=run_lint,
    description="Execute ruff lint check. Returns list of issues found.",
    annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
)
