"""Rule of Two enforcement for the tool set (design doc 5.3, 硬约束 6).

Rule of Two: a component holding two high-risk capabilities must not hold a
third.  The Generator holds (1) access to private code and (2) potentially
untrusted RAG content, so (3) network egress / external state mutation is
excluded.

Enforcement point
-----------------
:meth:`src.tools.registry.ToolRegistry.register` calls :func:`validate_tool_set`
and refuses to register a violating tool.  That is what turns Rule of Two from a
comment into a mechanism — before 2026-10-05 this module existed but nothing
called it (缺陷 8).

Two kinds of finding, deliberately kept apart
---------------------------------------------
The original version returned one list mixing *hard violations* with *heuristic
name warnings*, and its docstring said an empty list meant the set was safe.
That conflated a fact about capabilities with a guess about a name: a tool
called ``fetch_notes`` with ``openWorldHint=false`` would have been reported
exactly like a genuine violation — and once registration started refusing
violations, that guess would have blocked a perfectly safe tool.

So the split is now explicit:

* :func:`validate_tool_set` — hard violations.  Registration is refused.
* :func:`audit_tool_names`  — advisory only.  Logged, never blocking.
"""

from __future__ import annotations

from src.harness.safety.annotations import TOOL_ANNOTATIONS

#: Substrings that suggest a tool might reach the network.  Advisory only —
#: this is a guess about a *name*, not a statement about a capability.
_NETWORK_NAME_HINTS = ("http", "fetch", "send", "request", "curl", "wget", "socket")


class RuleOfTwoError(RuntimeError):
    """A tool (or tool set) violates Rule of Two and must not be registered."""


def validate_tool_set(tool_names: list[str]) -> list[str]:
    """Return hard Rule of Two violations.  Empty list means the set is safe.

    Two things count as a violation:

    1. The tool has no entry in :data:`TOOL_ANNOTATIONS`.  An unannotated tool
       cannot be evaluated at all, so silence would be indistinguishable from
       safety — which is the failure mode this module exists to prevent.
    2. The tool is ``openWorld`` *and* not ``readOnly``: network egress plus
       write capability in one component, i.e. the third risk factor.
    """
    violations: list[str] = []

    for name in tool_names:
        annotation = TOOL_ANNOTATIONS.get(name)
        if annotation is None:
            violations.append(
                f"Tool '{name}' has no entry in TOOL_ANNOTATIONS — Rule of Two cannot be "
                "evaluated for an unannotated tool"
            )
            continue

        if annotation["openWorldHint"] and not annotation["readOnlyHint"]:
            violations.append(
                f"Tool '{name}' is openWorld AND not readOnly — violates Rule of Two "
                "(network egress + write capability in one component)"
            )

    return violations


def audit_tool_names(tool_names: list[str]) -> list[str]:
    """Return advisory warnings for names that hint at network capability.

    Never blocks anything.  A name is not a capability, and a false positive
    here must not be able to break registration.
    """
    return [
        f"Tool '{name}' name suggests network capability — verify openWorldHint is false"
        for name in tool_names
        if any(hint in name.lower() for hint in _NETWORK_NAME_HINTS)
    ]


def enforce_tool_set(tool_names: list[str]) -> None:
    """Raise when the registered tool set violates Rule of Two."""
    violations = validate_tool_set(tool_names)
    if violations:
        joined = "\n".join(violations)
        raise RuntimeError(f"Tool set violates Rule of Two:\n{joined}")
