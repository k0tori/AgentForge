"""Tests for failing-test attribution (缺陷 18).

The property: the Generator must be able to tell "my test is wrong" from "my
implementation is wrong", because two consecutive real runs died on the former
while it kept editing ``src/``.

The second property is the guardrail: the hint must not become a licence to
delete the test.  A green suite that checks nothing is worse than a red one.
"""

from __future__ import annotations

from src.harness.evaluation.provenance import (
    MIXED,
    NO_FAILURES,
    REGRESSION,
    SELF_INFLICTED,
    UNKNOWN,
    ChangeManifest,
    attribute_failures,
    format_for_generator,
    parse_manifest,
)


def _diff(*entries: tuple[str, str], body: str = "") -> str:
    manifest = "\n".join(f"{status} {path}" for status, path in entries)
    return f"=== CHANGED FILES ({len(entries)}) ===\n{manifest}\n=== DIFF ===\n{body}"


# ---------------------------------------------------------------------------
# Reading the manifest
# ---------------------------------------------------------------------------


def test_manifest_is_parsed_from_a_real_diff():
    """Shape copied from an actual archived run."""
    diff = _diff(("A", "tests/_diag.py"), ("M", "src/models/tag.py"), body="--- /dev/null\n")

    manifest = parse_manifest(diff)

    assert manifest.added == ["tests/_diag.py"]
    assert manifest.modified == ["src/models/tag.py"]
    assert manifest.deleted == []


def test_deleted_files_are_parsed():
    manifest = parse_manifest(_diff(("D", "tests/test_old.py")))

    assert manifest.deleted == ["tests/test_old.py"]


def test_a_diff_without_a_manifest_yields_nothing():
    """No manifest means no attribution — the module must not guess."""
    assert parse_manifest("--- a/x.py\n+++ b/x.py\n") == ChangeManifest()
    assert parse_manifest("") == ChangeManifest()
    assert parse_manifest("(no changes)") == ChangeManifest()


def test_test_files_touched_is_reported():
    """Reported so that weakening a test is visible, not silent."""
    manifest = parse_manifest(
        _diff(("A", "tests/test_tag.py"), ("M", "tests/conftest.py"), ("M", "src/models/tag.py"))
    )

    assert manifest.test_files_touched == ["tests/conftest.py", "tests/test_tag.py"]


# ---------------------------------------------------------------------------
# Attribution
# ---------------------------------------------------------------------------


def test_no_failures_is_its_own_verdict():
    attribution = attribute_failures(_diff(("A", "src/x.py")), [])

    assert attribution.verdict == NO_FAILURES
    assert attribution.hint == ""


def test_failures_in_tests_written_this_sprint_are_self_inflicted():
    """The 2026-10-05 shape: the implementation was right, the assertion was not."""
    diff = _diff(("A", "tests/test_tag.py"), ("A", "src/models/tag.py"))

    attribution = attribute_failures(
        diff, ["tests/test_tag.py::test_tag_name_is_unique_string"]
    )

    assert attribution.verdict == SELF_INFLICTED
    assert attribution.introduced == ["tests/test_tag.py::test_tag_name_is_unique_string"]
    assert attribution.preexisting == []


def test_failures_in_untouched_tests_are_a_regression():
    diff = _diff(("A", "src/models/tag.py"))

    attribution = attribute_failures(diff, ["tests/test_user.py::test_create_user"])

    assert attribution.verdict == REGRESSION
    assert attribution.preexisting == ["tests/test_user.py::test_create_user"]
    assert "regression" in attribution.hint


def test_a_mix_is_reported_as_a_mix():
    diff = _diff(("A", "tests/test_tag.py"))

    attribution = attribute_failures(
        diff,
        ["tests/test_tag.py::test_new", "tests/test_user.py::test_old"],
    )

    assert attribution.verdict == MIXED
    assert attribution.introduced == ["tests/test_tag.py::test_new"]
    assert attribution.preexisting == ["tests/test_user.py::test_old"]


def test_no_manifest_means_unknown_not_self_inflicted():
    """Defaulting to "it's your test" would be unearned confidence.

    It is also the exact failure mode this project keeps finding in the
    Evaluator's causal attribution.
    """
    attribution = attribute_failures("--- a/x.py\n+++ b/x.py\n", ["tests/test_x.py::test_y"])

    assert attribution.verdict == UNKNOWN
    assert attribution.unknown == ["tests/test_x.py::test_y"]
    assert "Do not assume the tests are at fault" in attribution.hint


def test_a_failure_in_a_deleted_file_is_unattributable():
    diff = _diff(("D", "tests/test_gone.py"))

    attribution = attribute_failures(diff, ["tests/test_gone.py::test_x"])

    assert attribution.verdict == UNKNOWN
    assert attribution.unknown == ["tests/test_gone.py::test_x"]


def test_a_modified_test_file_counts_as_written_this_sprint():
    """Modifying a test is writing it — the assertion may well be new."""
    diff = _diff(("M", "tests/test_note.py"))

    attribution = attribute_failures(diff, ["tests/test_note.py::test_updated"])

    assert attribution.verdict == SELF_INFLICTED


# ---------------------------------------------------------------------------
# The guardrail
# ---------------------------------------------------------------------------


def test_the_hint_forbids_weakening_the_test():
    """Otherwise the fix becomes "delete the failing assertion".

    That would turn a red suite into a green one that checks nothing, which is
    worse than the problem being solved.
    """
    diff = _diff(("A", "tests/test_tag.py"))

    attribution = attribute_failures(diff, ["tests/test_tag.py::test_x"])
    hint = attribution.hint

    assert "Do NOT weaken, skip or delete the test" in hint
    assert "worse than a failing one" in hint


def test_the_hint_names_the_concrete_trap():
    """A generic "check your assertion" would not have helped.

    The run that motivated this failed on `isinstance(column.type, String)`,
    which is False for SQLModel's `AutoString`.
    """
    attribution = attribute_failures(_diff(("A", "tests/test_tag.py")), ["tests/test_tag.py::test_x"])

    assert "AutoString" in attribution.hint
    assert "__future__ import annotations" in attribution.hint


def test_the_regression_hint_says_not_to_touch_the_tests():
    attribution = attribute_failures(_diff(("A", "src/x.py")), ["tests/test_user.py::test_y"])

    assert "Fix src/, not the tests" in attribution.hint


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def test_nothing_is_rendered_when_nothing_failed():
    assert format_for_generator(attribute_failures(_diff(("A", "src/x.py")), [])) == ""


def test_the_rendered_section_lists_the_test_files_touched():
    diff = _diff(("A", "tests/test_tag.py"), ("A", "src/models/tag.py"))
    attribution = attribute_failures(diff, ["tests/test_tag.py::test_x"])

    rendered = format_for_generator(attribution)

    assert "FAILING TEST ATTRIBUTION" in rendered
    assert "tests/test_tag.py" in rendered


def test_attribution_serialises_for_the_report():
    attribution = attribute_failures(_diff(("A", "tests/test_tag.py")), ["tests/test_tag.py::test_x"])

    payload = attribution.as_dict()

    assert payload["verdict"] == SELF_INFLICTED
    assert payload["manifest"]["added"] == ["tests/test_tag.py"]
    assert payload["hint"]


# ---------------------------------------------------------------------------
# Wiring: does the attribution actually reach the Generator?
#
# The unit tests above prove the *module* is right.  They say nothing about
# whether the Evaluator uses it — and a correct function nobody calls is exactly
# the shape of several defects this project has already found (Rule of Two,
# TraceCollector, validate_tool_set).  So this one drives the real Evaluator
# with a scripted LLM and a real failing test on disk.
# ---------------------------------------------------------------------------


class _ScriptedEvaluatorLLM:
    """Fake LLM that returns a fixed Evaluator payload."""

    def __init__(self, payload: dict) -> None:
        self._payload = payload
        self.total_tokens_used = 0

    def build_messages(self, system: str, user: str) -> list:
        from langchain_core.messages import HumanMessage, SystemMessage

        return [SystemMessage(content=system), HumanMessage(content=user)]

    async def chat(self, messages, tools=None, tool_choice=None):  # noqa: ANN001, ARG002
        import json

        from langchain_core.messages import AIMessage

        return AIMessage(content=json.dumps(self._payload))


async def test_the_evaluator_puts_the_attribution_into_the_generator_feedback(tmp_path):
    import json

    from src.agents.evaluator import EvaluatorAgent
    from src.harness.observability.cost import CostTracker

    workspace = tmp_path / "ws"
    (workspace / "tests").mkdir(parents=True)
    (workspace / "tests" / "test_new.py").write_text(
        "def test_x():\n    assert False, 'written this sprint'\n", encoding="utf-8"
    )
    (workspace / "CONVENTIONS.md").write_text("# Conventions\n", encoding="utf-8")

    diff = "=== CHANGED FILES (1) ===\nA tests/test_new.py\n=== DIFF ===\n--- /dev/null\n"

    llm = _ScriptedEvaluatorLLM(
        {
            "criteria_results": [
                {"id": "mandatory-tests-pass", "status": "FAIL", "evidence": "suite is red"}
            ],
            "blocking_issues": ["suite is red"],
            "feedback": "make the suite pass",
            "dimension_scores": {"functional_correctness": 0},
        }
    )

    state = {
        "task_id": "t",
        "sprint_workspace": str(workspace),
        "codebase_path": str(workspace),
        "sprint_contract": [
            {
                "id": "mandatory-tests-pass",
                "description": "the suite passes",
                "status": "FAIL",
                "evidence": "",
                "verification": {"type": "suite"},
            }
        ],
        "code_diff": diff,
        "current_sprint": 1,
        "total_sprints": 1,
        "cost_tracker": CostTracker(),
    }

    result = await EvaluatorAgent(llm).execute(state)

    assert result["failure_attribution"]["verdict"] == "self_inflicted"
    assert "FAILING TEST ATTRIBUTION" in result["eval_feedback"]
    assert "Do NOT weaken, skip or delete the test" in result["eval_feedback"]
    # The attribution goes first: it changes what the rest of the feedback means.
    assert result["eval_feedback"].startswith("=== FAILING TEST ATTRIBUTION ===")
    assert json.loads(json.dumps(result["failure_attribution"]))  # JSON-serialisable for the report
