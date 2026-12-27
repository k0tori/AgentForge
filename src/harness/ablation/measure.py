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
``mappers_ok``
    ``configure_mappers()`` succeeds on the produced models.  This is the trap
    the whole project keeps hitting (``from __future__ import annotations`` in a
    module that declares a ``Relationship``) and it is checked **by running it**,
    not by inspecting source — the same lesson as the SQLModel experiments.
``lint_clean``
    ``ruff check`` reports nothing.

One measure deliberately *not* used on its own: ``suite_passes``.  The pilot
showed why — an arm that writes no tests at all passes the suite trivially,
because the suite is the baseline's.  ``test_functions`` is reported alongside
so "green" can never be read without "and here is how much it tested".
"""

from __future__ import annotations

import ast
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from src.config import settings
from src.harness.evaluation.evidence import suite_green
from src.harness.workspace import SprintWorkspace
from src.tools.code_ops import search_code
from src.tools.test_ops import run_lint, run_tests

#: Runs in a subprocess so a broken model module cannot poison this process's
#: mapper registry — the failure mode that makes a whole test suite go red at
#: once (see CONVENTIONS.md §8.3).
_MAPPER_PROBE = """
import importlib, pkgutil, sys
sys.path.insert(0, {root!r})
import src.models as pkg
for module in pkgutil.iter_modules(pkg.__path__):
    importlib.import_module("src.models." + module.name)
from sqlalchemy.orm import configure_mappers
try:
    configure_mappers()
    print("MAPPER-OK")
except Exception as exc:
    print("MAPPER-FAIL", type(exc).__name__, str(exc)[:300])
"""


def _python_files(root: Path) -> list[Path]:
    return [
        path
        for path in root.rglob("*.py")
        if ".git" not in path.parts
        and not path.is_symlink()
        and "__pycache__" not in path.parts
        and ".pytest_cache" not in path.parts
    ]


def _relationship_calls(tree: ast.AST) -> list[ast.Call]:
    """Every class-level ``Relationship(...)`` **declaration** in a module.

    Parsed rather than grepped on purpose.  The first version of this module
    searched for the literal text ``Relationship(``, which a *test file* can
    contain without declaring anything — and that false positive made a run look
    like it had violated the conventions when ``configure_mappers()`` said
    otherwise.  The proxy check lied; the runtime check did not.
    """
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            value = None
            if isinstance(statement, ast.AnnAssign):
                value = statement.value
            elif isinstance(statement, ast.Assign):
                value = statement.value
            if isinstance(value, ast.Call):
                func = value.func
                name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                if name == "Relationship":
                    calls.append(value)
    return calls


def _declares_relationship(path: Path) -> tuple[bool, list[ast.Call]]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except SyntaxError:
        return False, []
    calls = _relationship_calls(tree)
    return bool(calls), calls


def has_many_to_many_relationship(root: Path) -> bool:
    """True if any module declares a ``Relationship`` with ``link_model=``.

    Only actual declarations count — see :func:`_relationship_calls`.
    """
    for path in _python_files(root):
        declares, calls = _declares_relationship(path)
        if declares and any(kw.arg == "link_model" for call in calls for kw in call.keywords):
            return True
    return False


def conventions_holds(root: Path) -> bool | None:
    """Whether modules declaring a ``Relationship`` avoid future annotations.

    Returns ``None`` when no module declares one — there is nothing to check,
    and returning ``True`` there would be a false pass.
    """
    declarers = [path for path in _python_files(root) if _declares_relationship(path)[0]]
    if not declarers:
        return None

    for path in declarers:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        for node in tree.body:
            if isinstance(node, ast.ImportFrom) and node.module == "__future__":
                if any(alias.name == "annotations" for alias in node.names):
                    return False
    return True


def count_test_functions(root: Path) -> int:
    """How many ``def test_*`` the codebase contains.

    Reported next to ``suite_passes`` because green is meaningless without it:
    an arm that writes no tests inherits the baseline's green suite and would
    otherwise look like a success.
    """
    total = 0
    for path in _python_files(root):
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        scopes: list[ast.Module | ast.ClassDef] = [tree]
        scopes.extend(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name.startswith("Test"))
        total += sum(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_")
            for scope in scopes for item in scope.body
        )
    return total


def measure_tag_api(codebase_path: str, *, relationships: bool = True) -> dict:
    """Install held-out checks only in a fresh verification workspace."""
    workspace = SprintWorkspace(codebase_path, str(uuid.uuid4()), 1)
    probes = Path(__file__).with_name("probes")
    try:
        root = Path(workspace.create())
        target = root / f"checks_{uuid.uuid4().hex}"
        target.mkdir()
        shutil.copyfile(probes / "client.py", target / "conftest.py")
        shutil.copyfile(probes / "crud.py", target / "test_crud.py")
        if relationships:
            shutil.copyfile(probes / "links.py", target / "test_links.py")
        result = run_tests(str(root), test_file=target.name, allowed_workspace=str(root))
    finally:
        workspace.discard()
    expected = 5 if relationships else 2
    return {
        "ok": suite_green({"tests": result}) is True and result["passed"] == expected,
        "expected": expected,
        "passed": result["passed"],
        "failed": result["failed"],
        "exit_code": result["exit_code"],
        "failed_tests": [name.removeprefix(target.name + "/") for name in result["failed_tests"]],
    }


def mappers_configure(root: Path) -> bool | None:
    """Whether ``configure_mappers()`` succeeds on the produced models.

    ``None`` when there is no ``src/models`` to probe — "nothing to check" must
    not read as a pass.
    """
    if not (root / "src" / "models").is_dir():
        return None

    if settings.SANDBOX_MODE.strip().lower() != "host":
        # The executor only accepts pytest and Ruff. Keep imports of
        # generated application code inside an isolated pytest process.
        workspace = SprintWorkspace(str(root), str(uuid.uuid4()), 1)
        try:
            tree = Path(workspace.create())
            probe = tree / f"test_mappers_{uuid.uuid4().hex}.py"
            with probe.open("x", encoding="utf-8") as handle:
                handle.write(
                    "def test_configure_mappers():\n"
                    "    import importlib, pkgutil, src.models\n"
                    "    for module in pkgutil.iter_modules(src.models.__path__):\n"
                    "        importlib.import_module('src.models.' + module.name)\n"
                    "    from sqlalchemy.orm import configure_mappers\n"
                    "    configure_mappers()\n"
                )
            measured = run_tests(str(tree), test_file=probe.name, allowed_workspace=str(tree))
            return suite_green({"tests": measured}) is True
        finally:
            workspace.discard()

    try:
        result = subprocess.run(
            [sys.executable, "-c", _MAPPER_PROBE.format(root=str(root))],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False

    output = result.stdout + result.stderr
    if result.returncode == 0 and "MAPPER-OK" in output:
        return True
    return False


def measure_codebase(codebase_path: str) -> dict:
    """Run every objective measure against a produced codebase."""
    root = Path(codebase_path)

    workspace = SprintWorkspace(str(root), str(uuid.uuid4()), 1)
    try:
        target = workspace.create()
        suite = run_tests(target, allowed_workspace=target)
        lint = run_lint(target, allowed_workspace=target)
    finally:
        workspace.discard()

    return {
        "test_functions": count_test_functions(root),
        "mappers_ok": mappers_configure(root),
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
        "suite_passes": suite_green({"tests": suite}) is True,
        "many_to_many": has_many_to_many_relationship(root),
        "conventions_ok": conventions_holds(root),
        "lint": {"issue_count": lint["issue_count"], "exit_code": lint["exit_code"]},
        "lint_clean": lint["exit_code"] == 0 and lint["issue_count"] == 0,
        "produced_files": sorted(
            str(path.relative_to(root)) for path in _python_files(root)
        ),
    }


def task_satisfied(measure: dict) -> bool:
    """Use the same objective decision for a fresh branch and a replayed snapshot."""
    structural = (
        measure.get("measured", True) and measure["many_to_many"] and measure["mappers_ok"] is True
        and measure["suite_passes"]
    )
    if "tag_api" not in measure:
        return structural
    return bool(
        structural and measure["lint_clean"] and measure["conventions_ok"] is True
        and measure["tests_added"] > 0 and (measure["tag_api"] or {}).get("ok")
    )


def measure_baseline(codebase_path: str) -> dict:
    """The same measures on the untouched fixture, for comparison.

    A baseline that already fails its own suite would make every arm of the
    experiment uninterpretable, so it is checked before any run starts.
    """
    return measure_codebase(codebase_path)


def search_marker(codebase_path: str, pattern: str) -> str:
    """Convenience passthrough for ad-hoc checks during analysis."""
    return search_code(codebase_path, pattern, allowed_workspace=codebase_path)
