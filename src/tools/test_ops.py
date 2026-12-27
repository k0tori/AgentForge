from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from src.config import settings
from src.harness.safety.hooks import is_within_workspace
from src.harness.sandbox import runtime as sandbox_runtime
from src.harness.sandbox.client import run as run_in_executor
from src.harness.sandbox.commands import interrupt_with
from src.harness.sandbox.errors import SandboxUnavailableError
from src.harness.sandbox.protocol import NAME_RE
from src.tools.registry import registry

# Truncation limits for tool output
MAX_TEST_OUTPUT_CHARS = 3000
MAX_LINT_ISSUES = 50
_STATUS_LINE = re.compile(
    r"^(?P<node>[^\r\n]+?\.py::[^\r\n]+?)[ \t]+(?P<status>PASSED|FAILED|ERROR)"
    r"(?:[ \t]+\[\s*\d+%\])?[ \t]*\r?$", re.MULTILINE,
)
_SUMMARY_NODE = re.compile(r"^(?:FAILED|ERROR)[ \t]+(.+?\.py(?:::.+?)?)(?: - .*|[ \t]*\r?)$", re.MULTILINE)


def _validate_path(path: str, allowed_workspace: str | None) -> None:
    """Validate path exists and is within the allowed workspace."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {path}")
    if allowed_workspace and not is_within_workspace(path, allowed_workspace):
        raise PermissionError(
            f"Path '{path}' is outside allowed workspace: '{allowed_workspace}'"
        )


def _container_target(path: Path, workspace: Path) -> str:
    """Workspace-relative path used inside the container. Host absolute paths stay on the host."""
    relative = path.resolve().relative_to(workspace.resolve())
    return relative.as_posix() or "."


def _attempt_name(workspace: Path) -> str:
    root = Path(settings.SANDBOX_WORKSPACE_ROOT).resolve()
    if workspace.resolve().parent != root or NAME_RE.fullmatch(workspace.name) is None:
        raise SandboxUnavailableError(
            "Refusing to run outside an executor workspace. Nothing ran on the host."
        )
    return workspace.name


def _invoke(kind: str, workspace: Path, timeout: int, target: str = "") -> object:
    """Run pytest or ruff in the executor, or on the host only when SANDBOX_MODE=host."""
    mode = settings.SANDBOX_MODE.strip().lower()
    if mode == "host":
        sandbox_runtime.warn_host_mode_once()
        if kind == "pytest":
            host_argv = [sys.executable, "-m", "pytest", "-v", "--tb=short"]
            if target:
                host_argv.append(str(workspace / target))
        else:
            # --no-cache: run_lint is annotated readOnlyHint, and ruff would
            # otherwise write .ruff_cache into the workspace it inspects.
            host_argv = [
                sys.executable, "-m", "ruff", "check", "--no-cache", "--output-format=concise", "."
            ]
        with subprocess.Popen(
            host_argv,
            cwd=str(workspace),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process, interrupt_with(process.kill):
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            return subprocess.CompletedProcess(host_argv, process.returncode, stdout, stderr)
    if mode != "docker":
        raise SandboxUnavailableError(
            f"Unknown SANDBOX_MODE={settings.SANDBOX_MODE!r}. Use 'docker' or the explicit 'host' opt-in."
        )
    if not sandbox_runtime.docker_ready():
        raise SandboxUnavailableError(
            sandbox_runtime.last_sandbox_block_reason
            or "Sandbox executor is not reachable. Nothing ran on the host."
        )
    return run_in_executor(_attempt_name(workspace), kind, timeout, target)


def run_tests(path: str, test_file: str | None = None, allowed_workspace: str | None = None) -> dict:
    """Execute pytest in the given directory. Returns pass/fail counts and output."""
    _validate_path(path, allowed_workspace)
    p = Path(path)

    target = ""
    if test_file:
        if str(test_file).startswith("-"):
            return {
                "passed": 0,
                "failed": 0,
                "exit_code": 2,
                "output": "Refusing pytest option passed as test_file",
            }
        candidate = Path(test_file)
        if not candidate.is_absolute():
            candidate = p / candidate
        if allowed_workspace and not is_within_workspace(str(candidate), allowed_workspace):
            raise PermissionError(f"test_file '{test_file}' is outside allowed workspace")
        target = _container_target(candidate, p)

    try:
        result = _invoke("pytest", p, timeout=120, target=target)
        output = result.stdout + "\n" + result.stderr
        passed, failed = _test_counts(output)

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


def _test_counts(output: str) -> tuple[int, int]:
    """Use the last pytest summary. Earlier assertion text can quote unrelated counts."""
    for line in reversed(output.splitlines()):
        summary = line.strip("= ")
        if re.match(r"^\d+ (?:passed|failed|skipped|errors?|warnings?|xfailed|xpassed|deselected)\b", summary):
            counts = {key: int(value) for value, key in re.findall(r"(\d+) (passed|failed)\b", summary)}
            return counts.get("passed", 0), counts.get("failed", 0)
    statuses = [match["status"] for match in _STATUS_LINE.finditer(output)]
    return statuses.count("PASSED"), statuses.count("FAILED")


def _parse_failed_tests(output: str, limit: int = 20) -> list[str]:
    """Extract failing test node ids from pytest's ``-v`` output.

    pytest prints them as ``FAILED path::test_name - reason`` in the short test
    summary, and ``ERROR path::test_name`` for collection/setup errors.
    """
    # A long traceback can exhaust the sandbox output allowance before
    # pytest reaches its summary. Its verbose progress lines still have IDs.
    ids = dict.fromkeys(m[1].strip() for m in _SUMMARY_NODE.finditer(output))
    for row in _STATUS_LINE.finditer(output):
        if row["status"] in {"FAILED", "ERROR"}:
            ids.setdefault(row["node"].strip())
    return list(ids)[:limit]


def run_lint(path: str, allowed_workspace: str | None = None) -> dict:
    """Execute ruff check in the given directory. Returns issues list."""
    _validate_path(path, allowed_workspace)
    p = Path(path)

    try:
        result = _invoke("ruff", p, timeout=30)
        # Concise diagnostics have path:line:column, including Windows
        # drive paths. Ruff also prints success and summary lines to stdout.
        issues = [line for line in result.stdout.splitlines() if re.search(r":\d+:\d+:\s+\S", line)]
        if result.returncode and not issues:
            # A broken configuration or unavailable command is still a failure.
            detail = (result.stderr or result.stdout).strip()
            issues = [detail[:500] or f"Ruff failed with exit code {result.returncode}"]
        return {
            "issues": issues[:MAX_LINT_ISSUES],
            "exit_code": result.returncode,
            "issue_count": len(issues),
        }
    except subprocess.TimeoutExpired:
        return {"issues": ["Lint timed out (30s)"], "exit_code": -1, "issue_count": 1}


registry.register(
    name="run_tests",
    func=run_tests,
    description="Execute pytest in the given directory. Returns pass/fail counts and output.",
)

registry.register(
    name="run_lint",
    func=run_lint,
    description="Execute ruff lint check. Returns list of issues found.",
)
