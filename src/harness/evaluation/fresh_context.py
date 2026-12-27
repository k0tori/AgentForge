from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from src.harness.publish_guard import is_sensitive_path
from src.harness.workspace import is_ignored

# ---------------------------------------------------------------------------
# Diff presentation for the Evaluator
#
# A plain `code_diff[:8000]` is a false-negative factory: whatever falls past the
# cut-off is invisible, and the Evaluator reports it as *absent* — with evidence
# that reads like proof ("No src/models/tag.py appears in the diff").  On
# 2026-10-04 that is exactly what happened: the Generator wrote all seven Tag
# files and the suite passed 25/0, yet the Evaluator failed the sprint because a
# third of the 11,896-character diff was beyond the cut (缺陷 12).
#
# So the diff is now emitted with a manifest of every changed file, and any
# truncation elides whole files with an explicit marker instead of silently
# dropping the tail.
# ---------------------------------------------------------------------------

DIFF_SEPARATOR = "=== DIFF ==="

# 'A' = added, 'M' = modified, 'D' = deleted
DiffStatus = str


def build_diff_text(entries: list[tuple[DiffStatus, str, str]]) -> str:
    """Assemble the diff the Evaluator sees.

    Args:
        entries: ``(status, relative_path, chunk)`` for every changed file.
    """
    if not entries:
        return "(no changes)"

    manifest = "\n".join(f"{status} {path}" for status, path, _ in entries)
    body = "\n".join(chunk for _, _, chunk in entries)
    return (
        f"=== CHANGED FILES ({len(entries)}) ===\n"
        f"{manifest}\n"
        f"{DIFF_SEPARATOR}\n"
        f"{body}"
    )


def truncate_diff(diff_text: str, max_chars: int) -> str:
    """Truncate a diff without ever letting a file look absent.

    The manifest is always kept in full, and a file whose body does not fit is
    replaced by an explicit marker saying it *is* changed but was not shown.
    """
    if len(diff_text) <= max_chars:
        return diff_text

    if DIFF_SEPARATOR not in diff_text:
        # Unknown format — keep the head and say plainly that the rest exists.
        kept = diff_text[:max_chars]
        return (
            f"{kept}\n\n[TRUNCATED: {len(diff_text) - max_chars} more characters exist but "
            "are not shown. Do NOT conclude that anything is missing just because you "
            "cannot see it.]"
        )

    header, body = diff_text.split(DIFF_SEPARATOR, 1)
    header = f"{header}{DIFF_SEPARATOR}\n"

    chunks = _split_diff_chunks(body)
    budget = max_chars - len(header)
    kept: list[str] = []
    elided: list[str] = []

    for path, chunk in chunks:
        if len(chunk) <= budget:
            kept.append(chunk)
            budget -= len(chunk)
        else:
            elided.append(f"[ELIDED: {path} — {len(chunk)} chars not shown. "
                          f"This file IS changed; do not treat it as missing.]")

    out = header + "\n".join(kept + elided)
    if elided:
        out += (
            f"\n\n[{len(elided)} file(s) elided for length. They are present in the diff "
            "and were changed — judge them from the criteria and the test results, not "
            "from their absence here.]"
        )
    return out


def _split_diff_chunks(body: str) -> list[tuple[str, str]]:
    """Split a concatenated unified diff into per-file ``(path, chunk)`` pairs."""
    chunks: list[tuple[str, str]] = []
    current: list[str] = []
    current_path = ""

    for line in body.splitlines(keepends=True):
        if line.startswith("--- "):
            if current:
                chunks.append((current_path, "".join(current)))
            current = [line]
            current_path = ""
        elif line.startswith("+++ "):
            current.append(line)
            current_path = line[4:].strip()
            if current_path.startswith("b/"):
                current_path = current_path[2:]
        else:
            current.append(line)

    if current:
        chunks.append((current_path, "".join(current)))
    return chunks


# ---------------------------------------------------------------------------
# Current state of the artifact
#
# A diff only shows what changed *this sprint*.  Earlier sprints merge as
# checkpoints, so a criterion about a file that was written in sprint 2 is
# unverifiable in sprint 3 — the file exists, is correct, and produces no diff.
# Default-FAIL then turns "no evidence" into FAIL, which is a false negative of
# exactly the same family as 缺陷 12 (缺陷 16).
#
# The Evaluator's job is to verify the artifact, not the delta, so it is given
# the current contents of the workspace as well.
# ---------------------------------------------------------------------------

STATE_SECTION = "=== CURRENT FILES ==="
STATE_BODY_MARKER = "=== FILE CONTENTS ==="

# Directories whose contents are shown to the Evaluator.
DIGEST_DIRS = ("src", "tests")


def build_state_digest(workspace: str, max_chars: int) -> str:
    """Summarise the current contents of a sprint workspace.

    The file list is always complete; only bodies are elided, and every elided
    file says so explicitly.
    """
    root = Path(workspace)
    if not root.is_dir():
        return f"{STATE_SECTION}\n(workspace not found: {workspace})"

    files: list[Path] = []
    for sub in DIGEST_DIRS:
        base = root / sub
        if base.is_symlink() or not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            relative = path.relative_to(root)
            if path.is_symlink() or not path.is_file():
                continue
            if is_ignored(relative) or is_sensitive_path(relative.as_posix()):
                continue
            files.append(path)

    if not files:
        return f"{STATE_SECTION}\n(no Python sources found under {'/'.join(DIGEST_DIRS)})"

    rel_paths = [p.relative_to(root).as_posix() for p in files]
    listing = "\n".join(rel_paths)

    # Budget for bodies; the listing itself is never cut.
    header = f"{STATE_SECTION}\n{listing}\n\n{STATE_BODY_MARKER}\n"
    budget = max_chars - len(header)

    bodies: list[str] = []
    elided: list[str] = []
    for path, rel in zip(files, rel_paths, strict=True):
        try:
            content = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            elided.append(f"[ELIDED: {rel} — unreadable]")
            continue
        block = f"--- {rel} ({len(content)} chars) ---\n{content}\n"
        if len(block) <= budget:
            bodies.append(block)
            budget -= len(block)
        else:
            elided.append(
                f"[ELIDED: {rel} — {len(content)} chars not shown. "
                f"This file EXISTS in the workspace; do not treat it as missing.]"
            )

    out = header + "\n".join(bodies + elided)
    if elided:
        out += (
            f"\n\n[{len(elided)} file(s) elided for length. They exist in the workspace.]"
        )
    return out


@dataclass
class EvalInput:
    """Isolated input for the Evaluator.

    This is the enforcement mechanism for Fresh-context isolation (section 4.3).
    ONLY code_diff and sprint_contract are passed to the Evaluator.
    execution_trace, Generator's intermediate attempts, etc. are explicitly excluded.
    """

    code_diff: str
    sprint_contract: list[dict]


class FreshContextEvaluator:
    """Wraps Evaluator calls with explicit state trimming.

    The key invariant: the Evaluator NEVER sees the full AgentState.
    This class enforces that by construction, not by convention.
    """

    @staticmethod
    def build_eval_input(code_diff: str, sprint_contract: list[dict]) -> EvalInput:
        """Construct a trimmed input containing ONLY what the Evaluator should see."""
        return EvalInput(code_diff=code_diff, sprint_contract=sprint_contract)

    @staticmethod
    def validate_no_leakage(eval_input: EvalInput, full_state: dict) -> bool:
        """Verify that eval_input doesn't contain fields from full_state that should be hidden.

        This is a safety check for testing — not called in production flow.
        """
        forbidden_keys = {
            "execution_trace",
            "eval_feedback",
            "retry_count",
            # Generator-internal diagnostics added for the retry-recovery work.
            # They describe HOW the Generator behaved, which is exactly the kind
            # of context the Evaluator must not be biased by.
            "loop_stop_reason",
            "writes_completed",
            "generator_stuck",
            "replan_reason",
            # Structured trace (批次 3.1).  It is the same information as
            # execution_trace in a different shape, so it is forbidden for the
            # same reason.
            "trace_collector",
            "structured_trace",
            # Calibration drift report: it describes the Evaluator's own
            # scoring behaviour on other samples, so it must never bias a
            # later evaluation of this task.
            "calibration_report",
            # Retrieved contents: what the Generator chose to look up is
            # part of how it worked, and persistence computes retrieval
            # metrics from it outside the Evaluator entirely.
            "retrieval_contexts",
        }
        input_dict = eval_input.__dict__
        if any(key in input_dict for key in forbidden_keys):
            return False
        trace = full_state.get("execution_trace") or []
        if not trace:
            return True
        serialized = json.dumps(trace, default=str)
        visible = "\n".join([
            eval_input.code_diff,
            json.dumps(eval_input.sprint_contract, default=str),
        ])
        return serialized not in visible
