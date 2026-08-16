"""Monotonic clock protocol and a deterministic fake for tests.

Line assembly is driven by ``idle_ms`` timers (plan Parts 5/10). Every timed
semantic must be testable on a fake clock so burst boundaries are deterministic
and never depend on wall-clock timing.
"""

from __future__ import annotations

import math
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
        self._now = _milliseconds(start_ms, name="start_ms")

    def now_ms(self) -> float:
        return self._now

    def advance(self, ms: float) -> float:
        """Advance the clock by ``ms`` milliseconds and return the new time."""
        advanced = self._now + _milliseconds(ms, name="ms")
        if not math.isfinite(advanced):
            raise ValueError("clock value must remain finite")
        self._now = advanced
        return self._now


def _milliseconds(value: object, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if result < 0:
        raise ValueError("cannot advance a monotonic clock backwards")
    return result
