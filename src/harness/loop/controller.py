from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import ClassVar

from src.config import settings

ActionHash = str


@dataclass
class LoopController:
    """Controls the PGE loop: iteration limits, timeouts, budgets, repeat detection."""

    # Tools that must NEVER be blocked by repeat detection.
    #
    # Blocking a write guarantees zero progress for that iteration, which is
    # strictly worse than allowing a redundant write.  In the 2026-10-04 runs the
    # Generator was blocked out of every action it tried and ended up writing
    # nothing at all (see docs/gap-closure-plan-2026-10-04.md, 缺陷 14).
    NEVER_BLOCK_TOOLS: ClassVar[frozenset[str]] = frozenset({"write_file"})

    max_iterations: int = settings.MAX_ITERATIONS
    max_sprint_retries: int = settings.MAX_SPRINT_RETRIES
    token_budget: int = settings.TOKEN_BUDGET
    timeout_seconds: int = settings.TIMEOUT_SECONDS
    seen_actions: set[ActionHash] = field(default_factory=set)
    repeat_threshold: int = 3
    # Consecutive blocked (no-op) tool calls before the loop is considered stalled.
    stuck_block_threshold: int = 3
    _action_counts: dict[ActionHash, int] = field(default_factory=dict)
    _start_time: float = field(default_factory=time.time)
    _total_tokens: int = field(default=0)
    _token_baseline: int = field(default=0)
    _consecutive_blocks: int = field(default=0)
    _writes_completed: int = field(default=0)

    # ------------------------------------------------------------------ lifecycle

    def reset_for_new_loop(self, current_tokens: int = 0) -> None:
        """Reset all per-attempt state. Call this at the start of every attempt.

        Two independent reasons this must happen per attempt rather than per
        agent instance:

        1. ``_action_counts`` must not leak across retries.  Otherwise a read
           that was legitimate in attempt 1 is permanently BLOCKED by attempt 3,
           and the Generator loses the ability to inspect the very code it is
           supposed to fix.  That is the mechanism behind 缺陷 14.
        2. The timeout clock must measure THIS attempt, not the age of the agent
           object, which is created once in ``build_graph()`` (缺陷 3).
        """
        self.seen_actions = set()
        self._action_counts = {}
        self._consecutive_blocks = 0
        self._writes_completed = 0
        self._start_time = time.time()
        self._token_baseline = current_tokens
        self._total_tokens = current_tokens

    def reset_run(self, current_tokens: int = 0) -> None:
        """Start a fresh generator attempt.

        The controller lives on the long-lived GeneratorAgent, so timeout and
        repeat counts must be cleared per task. Otherwise the 300s budget
        expires for the whole process and identical reads get blocked later.
        """
        self._start_time = time.time()
        self._action_counts.clear()
        self.seen_actions.clear()
        self.reset_token_baseline(current_tokens)

    def reset_token_baseline(self, current_tokens: int = 0) -> None:
        """Record the token count at the start of a loop run.

        Kept for callers that only need to rebase the token budget; prefer
        :meth:`reset_for_new_loop`, which rebases everything.
        """
        self._token_baseline = current_tokens
        self._total_tokens = current_tokens

    # -------------------------------------------------------------------- budgets

    def check_iteration_budget(self, current: int) -> bool:
        """Return True if within budget (can continue)."""
        return current < self.max_iterations

    def check_token_budget(self, used: int) -> bool:
        """Return True if within token budget.

        Compares *delta from baseline* against the budget so that tokens
        consumed by earlier agents in the same LLMClient are not counted.
        """
        self._total_tokens = used
        return (used - self._token_baseline) < self.token_budget

    def check_timeout(self) -> bool:
        """Return True if within time budget."""
        elapsed = time.time() - self._start_time
        return elapsed < self.timeout_seconds

    def can_continue(self, iteration: int, tokens: int) -> bool:
        """Check all budgets at once. Return True if we can continue."""
        return (
            self.check_iteration_budget(iteration)
            and self.check_token_budget(tokens)
            and self.check_timeout()
        )

    # ----------------------------------------------------------- repeat detection

    def should_force_strategy_change(self, action_hash: ActionHash, tool_name: str = "") -> bool:
        """Return True if this action should be blocked as a repeat.

        ``write_file`` is never blocked (see ``NEVER_BLOCK_TOOLS``).
        """
        if tool_name in self.NEVER_BLOCK_TOOLS:
            return False
        count = self._action_counts.get(action_hash, 0)
        return count >= self.repeat_threshold

    def record_action(self, action_hash: ActionHash) -> None:
        """Record an action for repeat detection."""
        self._action_counts[action_hash] = self._action_counts.get(action_hash, 0) + 1
        self.seen_actions.add(action_hash)

    @staticmethod
    def hash_action(tool_name: str, args: dict) -> ActionHash:
        """Create a deterministic hash for a tool call."""
        content = f"{tool_name}:{sorted(args.items())}"
        return hashlib.sha256(content.encode()).hexdigest()[:16]

    # ------------------------------------------------------- progress / stalling

    def register_block(self) -> None:
        """Record a tool call that produced no work (blocked by any mechanism)."""
        self._consecutive_blocks += 1

    def register_progress(self) -> None:
        """Record a tool call that actually ran — the loop is still moving."""
        self._consecutive_blocks = 0

    def register_write(self) -> None:
        """Record a successful ``write_file``."""
        self._writes_completed += 1

    @property
    def consecutive_blocks(self) -> int:
        return self._consecutive_blocks

    @property
    def writes_completed(self) -> int:
        return self._writes_completed

    def is_stuck(self) -> bool:
        """True when no-op tool calls have piled up with nothing to show for it.

        This is a *mechanism* signal — "the loop is spinning" — not a quality
        score.  Routing may use it to trigger a replan, but it must never be
        folded into the Contract-level PASS/FAIL decision (hard constraint 3).
        """
        return self._consecutive_blocks >= self.stuck_block_threshold
