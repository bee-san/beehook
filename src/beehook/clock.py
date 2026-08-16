"""Monotonic clock protocol and a deterministic fake for tests.

Line assembly is driven by ``idle_ms`` timers (plan Parts 5/10). Every timed
semantic must be testable on a fake clock so burst boundaries are deterministic
and never depend on wall-clock timing.
"""

from __future__ import annotations

from typing import Protocol


class Clock(Protocol):
    """A monotonic millisecond clock."""

    def now_ms(self) -> float:  # pragma: no cover - protocol
        ...


class MonotonicClock:
    """Real monotonic clock backed by time.monotonic()."""

    def now_ms(self) -> float:
        import time

        return time.monotonic() * 1000.0


class FakeClock:
    """A manually advanced clock for deterministic tests."""

    def __init__(self, start_ms: float = 0.0) -> None:
        self._now = float(start_ms)

    def now_ms(self) -> float:
        return self._now

    def advance(self, ms: float) -> float:
        """Advance the clock by ``ms`` milliseconds and return the new time."""
        if ms < 0:
            raise ValueError("cannot advance a monotonic clock backwards")
        self._now += float(ms)
        return self._now
