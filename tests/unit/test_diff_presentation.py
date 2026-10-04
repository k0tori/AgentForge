"""Tests for diff presentation to the Evaluator (缺陷 12).

Background (docs/gap-closure-plan-2026-10-04.md 缺陷 12):

The Evaluator received `code_diff[:8000]`.  For the Tag task the real diff is
~11,900 characters, so roughly a third of it was invisible — and the Evaluator
reported the invisible files as *absent*, with evidence that reads like proof
("No src/models/tag.py appears in the diff").  That false negative poisoned the
retry loop: the feedback told the Generator to create files that already existed.

The fix: emit a manifest of every changed file, and elide per file with an
explicit marker instead of silently dropping the tail.
"""

from __future__ import annotations

from src.harness.evaluation.fresh_context import (
    DIFF_SEPARATOR,
    build_diff_text,
    truncate_diff,
)

FILE_A = ("A", "src/models/tag.py", "--- /dev/null\n+++ b/src/models/tag.py\nclass Tag: ...\n")
FILE_B = ("M", "src/main.py", "--- a/src/main.py\n+++ b/src/main.py\n+from src.routers import tag\n")
FILE_C = ("A", "tests/test_tag.py", "--- /dev/null\n+++ b/tests/test_tag.py\ndef test_x(): ...\n")


def test_manifest_lists_every_changed_file():
    """The manifest is the authoritative answer to 'does this file exist?'."""
    text = build_diff_text([FILE_A, FILE_B, FILE_C])

    assert "=== CHANGED FILES (3) ===" in text
    assert "A src/models/tag.py" in text
    assert "M src/main.py" in text
    assert "A tests/test_tag.py" in text
    assert DIFF_SEPARATOR in text


def test_no_changes_placeholder_is_preserved():
    assert build_diff_text([]) == "(no changes)"


def test_short_diff_is_returned_unchanged():
    text = build_diff_text([FILE_A, FILE_B])
    assert truncate_diff(text, max_chars=10_000) == text


def test_truncation_keeps_the_manifest_and_marks_elided_files():
    """The whole point: a file past the cut-off must not look absent."""
    text = build_diff_text([FILE_A, FILE_B, FILE_C])

    out = truncate_diff(text, max_chars=len(text) - 10)

    # manifest survives in full
    assert "=== CHANGED FILES (3) ===" in out
    assert "A src/models/tag.py" in out
    assert "M src/main.py" in out
    assert "A tests/test_tag.py" in out
    # and nothing is silently dropped
    assert "ELIDED" in out
    assert "IS changed" in out
    assert "do not treat it as missing" in out


def test_elision_names_the_file_it_elided():
    text = build_diff_text([FILE_A, FILE_B, FILE_C])

    out = truncate_diff(text, max_chars=len(text) - 10)

    elided_paths = [line for line in out.splitlines() if line.startswith("[ELIDED:")]
    assert elided_paths, "expected at least one elided file"
    assert any("src/main.py" in line or "tests/test_tag.py" in line for line in elided_paths)


def test_truncation_of_unknown_format_says_so_instead_of_silently_cutting():
    """A diff we cannot parse must still admit that content exists beyond the cut."""
    out = truncate_diff("x" * 200, max_chars=50)

    assert out.startswith("x" * 50)
    assert "TRUNCATED" in out
    assert "Do NOT conclude that anything is missing" in out
