from __future__ import annotations

import math

import pytest

from beehook.clock import FakeClock


def test_fake_clock_advances_deterministically():
    clock = FakeClock(12.5)

    assert clock.now_ms() == 12.5
    assert clock.advance(7.5) == 20.0
    assert clock.now_ms() == 20.0
    assert clock.advance(0) == 20.0


@pytest.mark.parametrize("value", [-1, math.inf, -math.inf, math.nan, True])
def test_fake_clock_rejects_invalid_start(value):
    with pytest.raises((TypeError, ValueError)):
        FakeClock(value)


@pytest.mark.parametrize("value", [-0.1, math.inf, -math.inf, math.nan, True])
def test_fake_clock_rejects_invalid_advancement(value):
    clock = FakeClock()

    with pytest.raises((TypeError, ValueError)):
        clock.advance(value)

    assert clock.now_ms() == 0.0


def test_fake_clock_rejects_finite_advance_that_would_overflow():
    clock = FakeClock(1e308)

    with pytest.raises(ValueError, match="finite"):
        clock.advance(1e308)

    assert clock.now_ms() == 1e308
