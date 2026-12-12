"""Executable guard for the "state" documents.

`README.md` has a table of capabilities that are implemented but **not wired
into the main chain**.  It has no test behind it, and on 2026-10-05 it was found
claiming that PostgreSQL persistence had "no table models" — a sentence that
stopped being true the moment batch 2 landed, and that nobody noticed because
nothing checks it.  Same class of risk for the defect lists in `docs/`.

These checks are static (no imports executed, no database, no network), so they
run as part of the normal unit suite.

What is checked
---------------
1. Every path the table references actually exists.
2. No module the table lists as "not enabled" is **reachable from
   ``src/main.py``** by imports.  This is the one that would have caught the
   persistence drift: once ``graph.py`` imported the storage layer, the row was
   a lie. A package path (``src/retrieval/``) counts as reachable when any of
   its *submodules* is reachable — checking only the package name itself let
   the RAG row survive after ``graph.py`` started importing retrieval
   submodules, because the empty ``__init__`` module name is never queued.
3. Where a row claims a method ``raise NotImplementedError``, the module really
   does.
4. Paths referenced in the docs point at files that exist — so deleting a
   module cannot silently leave dead references behind.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = REPO_ROOT / "src"

BACKTICKED = re.compile(r"`([^`]+)`")
#: A token that looks like a repo-relative path.
#:
#: ``.md`` is included deliberately: the references most likely to rot are the
#: doc-to-doc ones (a validation record that gets renamed, a defect list that
#: points at a file nobody wrote).  An earlier version only accepted ``.py``,
#: which meant a broken ``docs/validation/…md`` link sailed straight through.
PATH_TOKEN = re.compile(r"^[\w][\w./-]*/(?:[\w.-]+\.(?:py|md|toml|ya?ml|json|sh)|[\w.-]+/|)$")


def _read(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# README's "implemented but not enabled" table
# ---------------------------------------------------------------------------


def _not_enabled_rows() -> list[tuple[str, str, str]]:
    """``(capability, location, status)`` for each row of the README table.

    The three columns are: 能力 / 落点 / 状态.  The module path lives in the
    middle one — reading the wrong column would make every check below vacuous.
    """
    text = _read("README.md")
    section = text.split("## 已就绪但未启用", 1)[1].split("\n---", 1)[0]

    rows: list[tuple[str, str, str]] = []
    for line in section.splitlines():
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if len(cells) < 3 or set(cells[0]) <= {"-"} or cells[0] == "能力":
            continue
        rows.append((cells[0], cells[1], cells[2]))
    return rows


def _paths_in(cell: str) -> list[str]:
    return [token for token in BACKTICKED.findall(cell) if PATH_TOKEN.match(token)]


def _resolve(token: str) -> Path | None:
    """Resolve a doc path token to a real path, trying repo root and ``src/``."""
    for candidate in (REPO_ROOT / token, SRC_ROOT / token):
        if candidate.exists():
            return candidate
    return None


def _module_name(token: str) -> str | None:
    """Map a doc path token onto a module name under ``src``."""
    cleaned = token.rstrip("/")
    if cleaned.endswith(".py"):
        cleaned = cleaned[: -len(".py")]
    parts = [part for part in cleaned.split("/") if part]
    if not parts or parts[0] != "src":
        parts = ["src", *parts]
    if not (SRC_ROOT.joinpath(*parts[1:]).with_suffix(".py").exists() or SRC_ROOT.joinpath(*parts[1:]).is_dir()):
        return None
    return ".".join(parts)


# ---------------------------------------------------------------------------
# Static import graph
# ---------------------------------------------------------------------------


def _src_modules() -> dict[str, Path]:
    """Every importable module under ``src/``, keyed by dotted name."""
    modules: dict[str, Path] = {}
    for path in SRC_ROOT.rglob("*.py"):
        relative = path.relative_to(SRC_ROOT.parent).with_suffix("")
        parts = list(relative.parts)
        if parts[-1] == "__init__":
            parts.pop()
        modules[".".join(parts)] = path
    return modules


def _direct_imports(path: Path) -> set[str]:
    """Module names imported by ``path``, including imports inside functions."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _reachable_from_main() -> set[str]:
    """Modules transitively imported by ``src/main.py``."""
    modules = _src_modules()
    seen: set[str] = set()
    queue = ["src.main"]

    while queue:
        name = queue.pop()
        if name in seen or name not in modules:
            continue
        seen.add(name)
        queue.extend(_direct_imports(modules[name]))

    return seen


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def test_the_table_is_actually_parseable():
    """A guard that silently parses zero rows guards nothing.

    Rows leave the table as capabilities get wired into the main chain
    (RAG on 2026-11-16, calibration and RAGAS on 2026-12-12), and a row
    count threshold that cannot shrink would pressure keeping a false
    row — exactly the drift this guard exists to catch. So instead of a
    count, pin the *structure*: the section and table header must be
    present for the row parser to be meaningful at all. An empty table
    with its header intact is a parsed table; a missing header is a
    guard that has stopped guarding anything.
    """
    text = _read("README.md")
    assert "## 已就绪但未启用" in text
    section = text.split("## 已就绪但未启用", 1)[1].split("\n---", 1)[0]
    assert "| 能力 | 落点 | 状态 |" in section
    # Returns a list (possibly empty now); the checks below iterate it.
    assert isinstance(_not_enabled_rows(), list)


def test_every_referenced_path_exists():
    missing: list[str] = []
    for capability, location, _status in _not_enabled_rows():
        for token in _paths_in(location):
            if _resolve(token) is None:
                missing.append(f"{capability} -> {token}")
    assert missing == [], f"README references paths that do not exist: {missing}"


def test_nothing_listed_as_not_enabled_is_reachable_from_main():
    """The check that would have caught the persistence row going stale.

    If a module is imported (even indirectly) by ``src/main.py``, it *is* wired
    into the main chain, and listing it under "已就绪但未启用" is false.
    """
    reachable = _reachable_from_main()
    offenders: list[str] = []

    for capability, location, _status in _not_enabled_rows():
        for token in _paths_in(location):
            module = _module_name(token)
            if not module:
                continue
            # A package is reachable when any submodule is: imports name the
            # submodule (`src.retrieval.context`), never the empty package
            # `__init__`, so an exact-name check sails past a wired-in package.
            hit = next(
                (name for name in reachable if name == module or name.startswith(module + ".")),
                None,
            )
            if hit:
                offenders.append(f"{capability} -> {token} ({hit} is reachable from src.main)")

    assert offenders == [], (
        "these are listed as 'not enabled' but are imported by the main chain — "
        f"move them out of the table: {offenders}"
    )


def test_not_implemented_claims_are_true():
    """A row that says a method raises ``NotImplementedError`` must be right."""
    liars: list[str] = []

    for capability, location, status in _not_enabled_rows():
        if "NotImplementedError" not in status:
            continue
        tokens = _paths_in(location)
        if not tokens:
            liars.append(f"{capability}: claims NotImplementedError but names no module")
            continue
        for token in tokens:
            path = _resolve(token)
            if path is None or not path.is_file():
                continue
            if "NotImplementedError" not in path.read_text(encoding="utf-8"):
                liars.append(f"{capability}: {token} does not raise NotImplementedError")

    assert liars == [], f"stale stub claims in README: {liars}"


# ---------------------------------------------------------------------------
# Dead references anywhere in the docs
# ---------------------------------------------------------------------------

DOC_FILES = (
    "README.md",
    "AGENTS.md",
    "CLAUDE.md",
    "docs/ratchet-log.md",
    "docs/gap-closure-plan-2026-10-04.md",
    "docs/structural-defects.md",
)


@pytest.mark.parametrize("doc", DOC_FILES)
def test_docs_do_not_reference_missing_files(doc: str):
    """Deleting a module must not leave dead references behind.

    Only tokens that resolve unambiguously as repo paths are considered, and
    only those under a top-level directory that exists — prose like
    ``models/schemas/services/routers`` is skipped rather than flagged.
    """
    text = _read(doc)
    known_roots = {"src", "tests", "scripts", "docs", "toy-repo"}

    dead: list[str] = []
    for token in BACKTICKED.findall(text):
        if not PATH_TOKEN.match(token):
            continue
        cleaned = token.rstrip("/")
        if cleaned.split("/")[0] not in known_roots:
            continue
        if _resolve(token) is None:
            dead.append(token)

    assert dead == [], f"{doc} references files that do not exist: {sorted(set(dead))}"
