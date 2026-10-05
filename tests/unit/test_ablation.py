"""Tests for the ablation rig (批次 6.1).

The experiment is only worth running if the rig is trustworthy, so these cover
two things:

1. **The profiles are a valid experiment design.**  Capabilities must only ever
   be added between adjacent arms — an arm that *removed* something would make
   the comparison uninterpretable.  And looking up an unknown arm must raise
   rather than silently degrade into a different one.
2. **The measures are objective and their edge cases are honest.**  Most
   important: ``conventions_ok`` must return ``None`` when there is nothing to
   check, because "nothing to check" reading as ``True`` would be a false pass.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from src.harness.ablation.measure import conventions_holds, has_many_to_many_relationship, measure_codebase
from src.harness.ablation.profiles import FULL, PROFILES, resolve_profile

# ---------------------------------------------------------------------------
# Experiment design
# ---------------------------------------------------------------------------


def test_capabilities_are_only_ever_added():
    """No arm may remove a capability the previous arm had."""
    for before, after in zip(PROFILES, PROFILES[1:]):
        pairs = (
            ("guides", before.guides, after.guides),
            ("planner", before.planner, after.planner),
            ("sensors", before.sensors, after.sensors),
            ("loop", before.loop, after.loop),
        )
        for name, had, has in pairs:
            assert not (had and not has), f"{after.name} removed {name}, which {before.name} had"


def test_every_step_differs():
    """An arm identical to the previous one would waste a whole run."""
    for before, after in zip(PROFILES, PROFILES[1:]):
        assert (before.guides, before.planner, before.sensors, before.loop) != (
            after.guides,
            after.planner,
            after.sensors,
            after.loop,
        ), f"{after.name} is identical to {before.name}"


def test_the_last_arm_is_the_shipping_harness():
    """The ablation must never leave the product in a reduced configuration."""
    assert FULL.name == "full"
    assert (FULL.guides, FULL.planner, FULL.sensors, FULL.loop) == (True, True, True, True)


def test_resolve_profile_defaults_to_full():
    """Omitting the profile must mean the full harness, not the weakest arm."""
    assert resolve_profile(None) is FULL


def test_resolve_profile_rejects_unknown_names():
    """A typo must raise — silently running the wrong arm would invalidate runs."""
    with pytest.raises(ValueError, match="Unknown ablation profile"):
        resolve_profile("fulll")


@pytest.mark.parametrize("profile", PROFILES)
def test_resolve_profile_round_trips(profile):
    assert resolve_profile(profile.name) is profile


# ---------------------------------------------------------------------------
# Measures
# ---------------------------------------------------------------------------


def _write(root: Path, relative: str, source: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")


def test_many_to_many_is_detected(tmp_path: Path):
    _write(
        tmp_path,
        "src/models/note.py",
        "from sqlmodel import Relationship\n"
        "class Note:\n"
        "    tags: list[Tag] = Relationship(link_model=NoteTagLink)\n",
    )
    assert has_many_to_many_relationship(tmp_path) is True


def test_a_plain_relationship_is_not_counted_as_many_to_many(tmp_path: Path):
    """One-to-many also uses Relationship — only `link_model=` is many-to-many."""
    _write(
        tmp_path,
        "src/models/note.py",
        "from sqlmodel import Relationship\nclass Note:\n    author = Relationship(back_populates='notes')\n",
    )
    assert has_many_to_many_relationship(tmp_path) is False


def test_conventions_holds_when_no_module_declares_a_relationship(tmp_path: Path):
    """Nothing to check is NOT a pass."""
    _write(tmp_path, "src/models/user.py", "from __future__ import annotations\nclass User: pass\n")
    assert conventions_holds(tmp_path) is None


def test_conventions_violated_by_future_annotations(tmp_path: Path):
    _write(
        tmp_path,
        "src/models/note.py",
        "from __future__ import annotations\n"
        "from sqlmodel import Relationship\n"
        "class Note:\n    tags = Relationship(link_model=L)\n",
    )
    assert conventions_holds(tmp_path) is False


def test_conventions_ok_without_future_annotations(tmp_path: Path):
    _write(
        tmp_path,
        "src/models/note.py",
        "from sqlmodel import Relationship\nclass Note:\n    tags = Relationship(link_model=L)\n",
    )
    assert conventions_holds(tmp_path) is True


def test_measure_codebase_reports_a_failing_suite(tmp_path: Path):
    """The whole point of measuring the artefact: tests that fail are failures."""
    _write(tmp_path, "test_broken.py", "def test_no():\n    assert False\n")

    measure = measure_codebase(str(tmp_path))

    assert measure["suite"]["failed"] == 1
    assert measure["suite_passes"] is False


def test_measure_codebase_reports_a_green_suite(tmp_path: Path):
    _write(tmp_path, "test_ok.py", "def test_yes():\n    assert True\n")

    measure = measure_codebase(str(tmp_path))

    assert measure["suite"]["failed"] == 0
    assert measure["suite"]["exit_code"] == 0
    assert measure["suite_passes"] is True


def test_measure_codebase_lists_produced_files(tmp_path: Path):
    _write(tmp_path, "src/models/tag.py", "class Tag: pass\n")

    measure = measure_codebase(str(tmp_path))

    assert "src/models/tag.py" in measure["produced_files"]


# ---------------------------------------------------------------------------
# Graph wiring
# ---------------------------------------------------------------------------


def test_bare_arm_has_no_planner_node():
    """No Planner means no contract — the node must not exist, not just be skipped."""
    from src.workflow.graph import build_graph

    graph = build_graph(resolve_profile("bare"))

    assert "plan" not in graph.nodes
    assert "generate" in graph.nodes


@pytest.mark.parametrize("name", ["guides", "full"])
def test_arms_with_a_planner_keep_the_plan_node(name: str):
    from src.workflow.graph import build_graph

    assert "plan" in build_graph(resolve_profile(name)).nodes


def test_compiled_graphs_are_not_shared_between_arms():
    """A single global cache would silently reuse whichever arm compiled first.

    That is the kind of bug that quietly invalidates an experiment, so it is
    pinned: each arm must get its own compiled graph.
    """
    from src.workflow.graph import get_compiled_graph

    bare = get_compiled_graph(resolve_profile("bare"))
    full = get_compiled_graph(FULL)

    assert bare is not full
    assert get_compiled_graph(resolve_profile("bare")) is bare


def test_a_loopless_arm_merges_its_output_instead_of_discarding_it():
    """Otherwise the measurement says "produced nothing" when it produced junk.

    Those are different claims.  A contract-less arm would otherwise hit the
    empty-contract escalate branch and have its workspace deleted before anyone
    could measure it.
    """
    from src.harness.ablation.profiles import resolve_profile as resolve
    from src.workflow.graph import _route_and_cleanup

    state = {
        "sprint_contract": [],
        "ablation_profile": resolve("bare"),
        "sprint_workspace": "",
        "codebase_path": "",
        "task_id": "t",
        "current_sprint": 1,
    }

    assert _route_and_cleanup(state) == "end"


def test_the_full_arm_is_left_alone_by_the_ablation_hook():
    """The product's own routing must not be overridden when no arm is active."""
    from src.workflow.graph import _route_and_cleanup

    state = {
        "sprint_contract": [{"id": "c1", "status": "FAIL"}],
        "retry_count": 0,
        "replan_count": 0,
        "current_sprint": 1,
        "total_sprints": 1,
        "sprint_workspace": "",
        "codebase_path": "",
        "task_id": "t",
        "ablation_profile": None,
    }

    assert _route_and_cleanup(state) == "generate"
