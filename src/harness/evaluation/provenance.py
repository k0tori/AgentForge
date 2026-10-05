"""Attribute failing tests to the work this sprint did (缺陷 18).

The problem
-----------
Two consecutive real runs failed at the finish line for the same reason, and it
was not the implementation:

* 2026-10-04 — the Generator wrote four assertions that were wrong.
* 2026-10-05 — it wrote ``assert isinstance(column.type, String)``, which is
  ``False`` for SQLModel's ``AutoString`` (a ``TypeDecorator`` that *wraps*
  ``String``; it does not subclass it).  The implementation was correct.

``mandatory-tests-pass`` is not wrong — a deliverable whose own tests are broken
is broken.  But neither agent could tell "my test is wrong" from "my
implementation is wrong", and the Generator spent a whole sprint writing a
diagnostic probe instead of fixing anything.

What this module adds
---------------------
The diff the Evaluator already receives carries a manifest of every changed file
with an ``A``/``M``/``D`` status.  ``run_tests`` already returns the failing node
ids.  Crossing the two answers a question that was previously invisible:

    **Are the failing tests ones this sprint just wrote?**

That is a *fact*, not a judgement, and it is the fact the Generator needed.

One guardrail, deliberately included
------------------------------------
Telling a model "your test is probably wrong" invites it to weaken or delete the
test.  A green suite that checks nothing is worse than a red one, so the hint
says so explicitly, and the manifest of test files touched is reported alongside.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MANIFEST_HEADER = "=== CHANGED FILES"
DIFF_SEPARATOR = "=== DIFF ==="

#: Every failing test is in a file this sprint wrote.
SELF_INFLICTED = "self_inflicted"
#: Every failing test is in a file this sprint did not touch.
REGRESSION = "regression"
#: Both kinds are present.
MIXED = "mixed"
#: Nothing failed.
NO_FAILURES = "no_failures"
#: The diff has no manifest, so nothing can be attributed.
UNKNOWN = "unknown"


@dataclass(frozen=True)
class ChangeManifest:
    """Which files this sprint added, modified and deleted."""

    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)

    @property
    def touched(self) -> set[str]:
        return set(self.added) | set(self.modified)

    @property
    def test_files_touched(self) -> list[str]:
        """Test files this sprint wrote — reported so weakening one is visible."""
        return sorted(path for path in self.touched if _looks_like_a_test(path))

    def as_dict(self) -> dict:
        return {
            "added": self.added,
            "modified": self.modified,
            "deleted": self.deleted,
            "test_files_touched": self.test_files_touched,
        }


def _looks_like_a_test(path: str) -> bool:
    name = path.rsplit("/", 1)[-1]
    return name.startswith("test_") or name.endswith("_test.py") or "/tests/" in f"/{path}"


def parse_manifest(diff_text: str) -> ChangeManifest:
    """Read the ``=== CHANGED FILES`` manifest out of a diff.

    Returns an empty manifest when there is no manifest — never guesses.
    """
    if not diff_text or not diff_text.startswith(MANIFEST_HEADER):
        return ChangeManifest()

    header = diff_text.split(DIFF_SEPARATOR, 1)[0]
    added: list[str] = []
    modified: list[str] = []
    deleted: list[str] = []

    for line in header.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        status, _, path = line.partition(" ")
        path = path.strip()
        if not path:
            continue
        if status == "A":
            added.append(path)
        elif status == "M":
            modified.append(path)
        elif status == "D":
            deleted.append(path)

    return ChangeManifest(added=added, modified=modified, deleted=deleted)


@dataclass(frozen=True)
class FailureAttribution:
    """Where the failing tests came from, and what to do about it."""

    verdict: str
    introduced: list[str] = field(default_factory=list)
    preexisting: list[str] = field(default_factory=list)
    unknown: list[str] = field(default_factory=list)
    manifest: ChangeManifest = field(default_factory=ChangeManifest)
    hint: str = ""

    def as_dict(self) -> dict:
        return {
            "verdict": self.verdict,
            "introduced": self.introduced,
            "preexisting": self.preexisting,
            "unknown": self.unknown,
            "manifest": self.manifest.as_dict(),
            "hint": self.hint,
        }


_SELF_INFLICTED_HINT = """\
Every failing test lives in a file this sprint added or changed:
{list}

A test you just wrote that fails is more likely to be the test than the
implementation. Before touching src/, re-read the assertion and check what it
actually compares — for example `isinstance(column.type, String)` is False for
SQLModel's `AutoString`, which *wraps* `String` rather than subclassing it, and a
`Relationship` declared in a module with `from __future__ import annotations`
fails to configure.

Do NOT weaken, skip or delete the test to make it pass. A suite that no longer
checks anything is worse than a failing one, and the harness records which test
files this sprint touched."""

_REGRESSION_HINT = """\
Every failing test lives in a file this sprint did NOT touch:
{list}

So this is a regression: behaviour that used to work is broken.
Fix src/, not the tests."""

_MIXED_HINT = """\
Some failures are in files this sprint wrote and some are not:
  written this sprint: {introduced}
  pre-existing:        {preexisting}

Treat them as two separate problems rather than assuming a single cause. Do not
weaken the pre-existing tests."""

_UNKNOWN_HINT = """\
No file manifest was available in the diff, so the failing tests could not be
attributed to this sprint's work. Do not assume the tests are at fault."""


def attribute_failures(diff_text: str, failed_tests: list[str]) -> FailureAttribution:
    """Classify each failing test as written-this-sprint or pre-existing."""
    manifest = parse_manifest(diff_text)

    if not failed_tests:
        return FailureAttribution(verdict=NO_FAILURES, manifest=manifest)

    if not manifest.touched and not manifest.deleted:
        # No manifest means no attribution.  Defaulting to "it's your test" here
        # would be exactly the unearned confidence this project keeps finding in
        # the Evaluator.
        return FailureAttribution(
            verdict=UNKNOWN, unknown=list(failed_tests), manifest=manifest, hint=_UNKNOWN_HINT
        )

    touched = manifest.touched
    introduced, preexisting, unknown = [], [], []

    for node_id in failed_tests:
        path = node_id.split("::", 1)[0]
        if path in touched:
            introduced.append(node_id)
        elif path in manifest.deleted:
            # A test in a deleted file cannot have failed; treat as unattributable
            # rather than inventing an explanation.
            unknown.append(node_id)
        else:
            preexisting.append(node_id)

    if introduced and not preexisting and not unknown:
        verdict = SELF_INFLICTED
        hint = _SELF_INFLICTED_HINT.format(list=_bullets(introduced))
    elif preexisting and not introduced and not unknown:
        verdict = REGRESSION
        hint = _REGRESSION_HINT.format(list=_bullets(preexisting))
    elif introduced or preexisting:
        verdict = MIXED
        hint = _MIXED_HINT.format(
            introduced=", ".join(introduced) or "none",
            preexisting=", ".join(preexisting) or "none",
        )
    else:
        verdict = UNKNOWN
        hint = _UNKNOWN_HINT

    return FailureAttribution(
        verdict=verdict,
        introduced=introduced,
        preexisting=preexisting,
        unknown=unknown,
        manifest=manifest,
        hint=hint,
    )


def _bullets(items: list[str], limit: int = 10) -> str:
    shown = items[:limit]
    text = "\n".join(f"  - {item}" for item in shown)
    if len(items) > limit:
        text += f"\n  - … and {len(items) - limit} more"
    return text


def format_for_generator(attribution: FailureAttribution) -> str:
    """Render the attribution as a section of the Generator's retry feedback."""
    if attribution.verdict in (NO_FAILURES,):
        return ""
    if attribution.verdict == UNKNOWN and not attribution.hint:
        return ""

    lines = ["=== FAILING TEST ATTRIBUTION ===", attribution.hint]
    if attribution.manifest.test_files_touched:
        lines.append(
            "Test files this sprint wrote: " + ", ".join(attribution.manifest.test_files_touched)
        )
    return "\n".join(lines)
