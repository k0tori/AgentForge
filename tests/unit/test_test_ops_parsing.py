"""Tests for parsing pytest output into actionable sensor results.

Context: on 2026-10-04 the Evaluator reported "Independent run: 20 passed, 1 failed"
and then wrote, verbatim:

    "I could not obtain per-test output to pin the exact node id, so the Generator
     must run `pytest tests/test_tag_data_layer.py -v` and fix whichever assertion is red."

The counts alone are not actionable — the Generator cannot fix a test it cannot
locate.  `run_tests` was already running ``pytest -v``; the failing node ids were
simply being thrown away.
"""

from __future__ import annotations

import subprocess

from src.tools import test_ops
from src.tools.test_ops import _parse_failed_tests

PYTEST_V_OUTPUT = """\
============================= test session starts ==============================
collected 21 items

tests/test_user.py::test_create_user PASSED                              [  4%]
tests/test_tag_data_layer.py::test_tag_columns FAILED                    [ 52%]
tests/test_tag_data_layer.py::test_tag_table_name PASSED                 [ 57%]

=================================== FAILURES ===================================
_____________________________ test_tag_columns _________________________________

    def test_tag_columns() -> None:
>       assert id_column.autoincrement is True
E       AssertionError: assert 'auto' is True

=========================== short test summary info ============================
FAILED tests/test_tag_data_layer.py::test_tag_columns - AssertionError: assert 'auto'
1 failed, 20 passed in 0.71s
"""

COLLECTION_ERROR_OUTPUT = """\
============================= test session starts ==============================
ERROR tests/test_tag.py
!!!!!!! Interrupted: 1 error during collection !!!!!!!
1 error in 0.12s
"""


def test_extracts_failing_node_ids():
    assert _parse_failed_tests(PYTEST_V_OUTPUT) == [
        "tests/test_tag_data_layer.py::test_tag_columns"
    ]


def test_extracts_collection_errors_too():
    """A collection error is the one case where 'no failed tests' is most misleading."""
    assert _parse_failed_tests(COLLECTION_ERROR_OUTPUT) == ["tests/test_tag.py"]


def test_deduplicates_repeated_mentions():
    """pytest prints a failing test in the FAILURES section and the summary."""
    output = (
        "FAILED tests/a.py::test_x - boom\n"
        "FAILED tests/a.py::test_x - boom\n"
    )
    assert _parse_failed_tests(output) == ["tests/a.py::test_x"]


def test_returns_empty_when_everything_passes():
    assert _parse_failed_tests("25 passed in 0.31s") == []


def test_respects_the_limit():
    output = "\n".join(f"FAILED tests/a.py::test_{i}" for i in range(50))
    assert len(_parse_failed_tests(output, limit=5)) == 5


def test_verbose_progress_recovers_failure_ids_when_output_stops_mid_traceback(tmp_path, monkeypatch):
    output = (
        "tests/test_tag.py::test_create PASSED                  [ 33%]\n"
        "tests/test_tag.py::test_detach[red blue] FAILED        [ 66%]\n"
        "tests/test_tag.py::test_remove FAILED                 [100%]\n"
        + "traceback\n" * 1700
    )
    result = subprocess.CompletedProcess([], 1, output[:16384], "broken pipe")
    monkeypatch.setattr(test_ops, "_invoke", lambda *a, **kw: result)
    suite = test_ops.run_tests(str(tmp_path))
    assert (suite["passed"], suite["failed"]) == (1, 2)
    assert suite["failed_tests"] == [
        "tests/test_tag.py::test_detach[red blue]", "tests/test_tag.py::test_remove",
    ]


def test_pytest_summary_beats_numbers_quoted_in_assertion_output():
    output = "E   assert '999 passed' == '10 failed'\n====== 2 failed, 3 passed in 0.92s ======\n"
    assert test_ops._test_counts(output) == (3, 2)
    assert test_ops._test_counts("=== 3 skipped in 0.01s ===") == (0, 0)
    assert test_ops._test_counts("text about 100 passed, 1 failed") == (0, 0)


def test_node_ids_with_spaces_are_kept_and_deduplicated():
    output = (
        "tests/test_a.py::test_one[red blue] FAILED [100%]\n"
        "FAILED tests/test_a.py::test_one[red blue] - assertion failure\n"
        "ERROR tests/test_b.py::test_missing - db setup\n"
    )
    assert _parse_failed_tests(output) == ["tests/test_a.py::test_one[red blue]", "tests/test_b.py::test_missing"]


def test_ruff_counts_only_diagnostics_and_not_its_status_lines(tmp_path, monkeypatch):
    result = subprocess.CompletedProcess([], 0, stdout="All checks passed!\n", stderr="")
    monkeypatch.setattr(test_ops, "_invoke", lambda *args, **kwargs: result)
    assert test_ops.run_lint(str(tmp_path)) == {"issues": [], "issue_count": 0, "exit_code": 0}
    result.returncode = 1
    real = [r"C:\repo\main.py:2:3: F401 [*] unused import", "a.py:3:9: invalid-syntax: unexpected token"]
    result.stdout = "\n".join([*real, "Found 2 errors.", "[*] 1 fixable with the --fix option."])
    assert test_ops.run_lint(str(tmp_path)) == {"issues": real, "issue_count": 2, "exit_code": 1}
    result.returncode = 2
    result.stdout = ""
    result.stderr = "Invalid configuration"
    assert test_ops.run_lint(str(tmp_path))["issues"] == ["Invalid configuration"]


def test_real_ruff_returns_zero_for_clean_code_and_one_for_an_unused_import(tmp_path):
    path = tmp_path / "example.py"
    path.write_text("value = 1\n")
    assert test_ops.run_lint(str(tmp_path))["issue_count"] == 0
    path.write_text("import os\n")
    lint = test_ops.run_lint(str(tmp_path))
    assert lint["exit_code"] == 1
    assert lint["issue_count"] == 1
    assert "F401" in lint["issues"][0]
