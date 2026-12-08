"""Regression tests for real UTC run metadata and backward-clock correction."""

from datetime import datetime, timedelta, timezone

import pytest

from analytics import run_clock


@pytest.mark.parametrize("wall_offset,elapsed,expected_offset", [
    (5, 2, 5),       # Ordinary UTC timestamps are preserved.
    (-3, 0.25, 0.25),  # A backward adjustment uses monotonic elapsed time.
    (-10, 0, 0),     # Timestamps remain ordered even for an immediate finish.
])
def test_audit_timestamps_remain_ordered(monkeypatch, wall_offset, elapsed, expected_offset):
    start = datetime(2026, 2, 1, tzinfo=timezone.utc)
    instants = iter((start, start + timedelta(seconds=wall_offset)))
    ticks = iter((100.0, 100.0 + elapsed))
    monkeypatch.setattr(run_clock, "_utc_now", lambda: next(instants))
    monkeypatch.setattr(run_clock, "monotonic", lambda: next(ticks))

    clock = run_clock.RunClock.start()
    assert datetime.fromisoformat(clock.started_at) == start
    assert datetime.fromisoformat(clock.finished_at()) == start + timedelta(seconds=expected_offset)
