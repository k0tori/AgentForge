from __future__ import annotations

import time

from src.harness.loop.controller import LoopController


def test_iteration_budget():
    """Test iteration budget check."""
    ctrl = LoopController(max_iterations=5)
    assert ctrl.check_iteration_budget(0) is True
    assert ctrl.check_iteration_budget(4) is True
    assert ctrl.check_iteration_budget(5) is False


def test_token_budget():
    """Test token budget check."""
    ctrl = LoopController(token_budget=1000)
    assert ctrl.check_token_budget(500) is True
    assert ctrl.check_token_budget(1000) is False


def test_repeat_detection():
    """Test action repeat detection."""
    ctrl = LoopController(repeat_threshold=3)
    action_hash = "abc123"

    assert ctrl.should_force_strategy_change(action_hash) is False
    ctrl.record_action(action_hash)
    assert ctrl.should_force_strategy_change(action_hash) is False
    ctrl.record_action(action_hash)
    assert ctrl.should_force_strategy_change(action_hash) is False
    ctrl.record_action(action_hash)
    assert ctrl.should_force_strategy_change(action_hash) is True


def test_reset_run_clears_timeout_and_repeats():
    """Each generator attempt gets a fresh timeout and repeat history."""
    ctrl = LoopController(timeout_seconds=10, repeat_threshold=3)
    ctrl._start_time = time.time() - 100
    assert ctrl.check_timeout() is False
    action = LoopController.hash_action("read_file", {"path": "/tmp/a.py"})
    for _ in range(3):
        ctrl.record_action(action)
    assert ctrl.should_force_strategy_change(action) is True

    ctrl.reset_run(current_tokens=5)
    assert ctrl.check_timeout() is True
    assert ctrl.should_force_strategy_change(action) is False
    assert ctrl.check_token_budget(5) is True


def test_hash_action_deterministic():
    """Test that action hashing is deterministic."""
    h1 = LoopController.hash_action("read_file", {"path": "/foo"})
    h2 = LoopController.hash_action("read_file", {"path": "/foo"})
    assert h1 == h2


def test_hash_action_different_args():
    """Test that different args produce different hashes."""
    h1 = LoopController.hash_action("read_file", {"path": "/foo"})
    h2 = LoopController.hash_action("read_file", {"path": "/bar"})
    assert h1 != h2


# ---------------------------------------------------------------------------
# Retry-recovery work (docs/gap-closure-plan-2026-10-04.md, 缺陷 3 / 14)
# ---------------------------------------------------------------------------


def test_reset_for_new_loop_clears_repeat_counts():
    """Repeat counts must not leak across retries.

    Otherwise a read that was legitimate in attempt 1 is permanently blocked by
    attempt 3, and the Generator loses the ability to inspect the code it is
    supposed to fix (缺陷 14).
    """
    ctrl = LoopController(repeat_threshold=3)
    action_hash = "abc123"
    for _ in range(3):
        ctrl.record_action(action_hash)
    assert ctrl.should_force_strategy_change(action_hash) is True

    ctrl.reset_for_new_loop(current_tokens=5000)

    assert ctrl.should_force_strategy_change(action_hash) is False
    assert ctrl.seen_actions == set()


def test_reset_for_new_loop_rebases_timeout_clock():
    """The timeout must measure the current attempt, not the age of the agent (缺陷 3)."""
    ctrl = LoopController(timeout_seconds=30)
    # Simulate an agent object built long before this attempt started
    ctrl._start_time = time.time() - 100
    assert ctrl.check_timeout() is False

    ctrl.reset_for_new_loop()
    assert ctrl.check_timeout() is True


def test_write_file_is_never_blocked():
    """Blocking a write guarantees zero progress, which is worse than a redundant write."""
    ctrl = LoopController(repeat_threshold=3)
    action_hash = LoopController.hash_action("write_file", {"path": "/w/x.py"})

    for _ in range(10):
        ctrl.record_action(action_hash)

    assert ctrl.should_force_strategy_change(action_hash, "write_file") is False
    # reads are still subject to repeat detection
    read_hash = LoopController.hash_action("read_file", {"path": "/w/x.py"})
    for _ in range(3):
        ctrl.record_action(read_hash)
    assert ctrl.should_force_strategy_change(read_hash, "read_file") is True


def test_stuck_detection_resets_on_progress():
    """Consecutive blocks mark the loop as stalled; any real work clears it."""
    ctrl = LoopController(stuck_block_threshold=3)

    assert ctrl.is_stuck() is False
    ctrl.register_block()
    ctrl.register_block()
    assert ctrl.is_stuck() is False
    ctrl.register_block()
    assert ctrl.is_stuck() is True
    assert ctrl.consecutive_blocks == 3

    ctrl.register_progress()
    assert ctrl.is_stuck() is False
    assert ctrl.consecutive_blocks == 0


def test_writes_completed_counts_only_successful_writes():
    """writes_completed is the evidence used to decide 'this attempt changed nothing'."""
    ctrl = LoopController()
    assert ctrl.writes_completed == 0
    ctrl.register_write()
    ctrl.register_write()
    assert ctrl.writes_completed == 2

    ctrl.reset_for_new_loop()
    assert ctrl.writes_completed == 0
