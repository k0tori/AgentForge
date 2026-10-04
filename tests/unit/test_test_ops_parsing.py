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
