"""Ring buffer unit tests (plan Part 7 + 10.2 audio row).

All timed semantics run on ``FakeClock`` so the sample clock, gap-fill, drift
detection, epoch handling, and eviction are deterministic without a device.
"""

from __future__ import annotations

import struct

import pytest

from beehook.audio.ring import (
    RING_SECONDS,
    AudioFormat,
    RingBuffer,
    WindowEvicted,
)
from beehook.clock import FakeClock


def _fmt(rate: int = 48_000, channels: int = 2) -> AudioFormat:
    return AudioFormat(rate=rate, channels=channels, bits=16)


def _pcm(frames: int, channels: int, value: int = 0) -> bytes:
    return struct.pack("<" + "h" * (frames * channels), *([value] * (frames * channels)))


class TestAudioFormat:
    def test_bytes_per_frame_is_channels_times_two(self):
        assert _fmt(channels=2).bytes_per_frame == 4
        assert _fmt(channels=1).bytes_per_frame == 2

    def test_rejects_non_s16le(self):
        with pytest.raises(ValueError):
            AudioFormat(rate=48_000, channels=2, bits=24)

    def test_rejects_non_positive_rate_or_channels(self):
        with pytest.raises(ValueError):
            AudioFormat(rate=0, channels=2, bits=16)
        with pytest.raises(ValueError):
            AudioFormat(rate=48_000, channels=0, bits=16)


class TestCapacity:
    def test_capacity_frames_is_ring_seconds_times_rate(self):
        ring = RingBuffer(_fmt(rate=44_100, channels=2), clock=FakeClock())
        assert ring.capacity_frames == RING_SECONDS * 44_100

    def test_starts_empty_with_zero_frames_written(self):
        ring = RingBuffer(_fmt(), clock=FakeClock())
        assert ring.frames_written == 0
        assert ring.epoch == 0


class TestWriteAndClock:
    def test_write_advances_frames_written(self):
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=FakeClock())
        ring.write(_pcm(100, 2))
        assert ring.frames_written == 100

    def test_partial_trailing_frame_is_rejected(self):
        ring = RingBuffer(_fmt(channels=2), clock=FakeClock())
        with pytest.raises(ValueError):
            ring.write(b"\x00\x00\x00")  # 3 bytes, not a whole 4-byte frame

    def test_frame_at_maps_wallclock_to_sample_index_via_anchor(self):
        clock = FakeClock(1_000.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        ring.write(_pcm(48_000, 2))  # exactly 1 s of audio at t=1000ms
        # A time 500 ms before "now" maps 500 ms * 48 frames/ms earlier.
        assert ring.frame_at(clock.now_ms() - 500.0) == 48_000 - 500 * 48

    def test_frame_at_is_clamped_to_the_live_span(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        ring.write(_pcm(1_000, 2))
        span = ring.live_span()
        # Ask for a time far in the past/future; result stays inside the span.
        assert ring.frame_at(-10_000.0) >= span[0]
        assert ring.frame_at(10_000.0) <= span[1]


class TestReadFrames:
    def test_reads_back_written_frames_by_absolute_index(self):
        ring = RingBuffer(_fmt(rate=48_000, channels=1), clock=FakeClock())
        ring.write(_pcm(10, 1, value=7))
        data = ring.read_frames(0, 10)
        assert data == _pcm(10, 1, value=7)

    def test_wraparound_overwrites_oldest_and_reads_newest(self):
        fmt = AudioFormat(rate=10, channels=1, bits=16)  # tiny ring for the test
        ring = RingBuffer(fmt, clock=FakeClock(), ring_seconds=1)  # capacity 10 frames
        ring.write(_pcm(6, 1, value=1))
        ring.write(_pcm(6, 1, value=2))  # total 12 frames written into a 10-frame ring
        lo, hi = ring.live_span()
        assert lo == 2 and hi == 12  # oldest two frames evicted
        # Frames 2..12 are readable; the last six are value 2.
        tail = ring.read_frames(6, 6)
        assert tail == _pcm(6, 1, value=2)

    def test_reading_an_evicted_window_raises_window_evicted(self):
        fmt = AudioFormat(rate=10, channels=1, bits=16)
        ring = RingBuffer(fmt, clock=FakeClock(), ring_seconds=1)
        ring.write(_pcm(15, 1, value=1))  # only frames 5..15 survive
        with pytest.raises(WindowEvicted):
            ring.read_frames(0, 3)


class TestGapFill:
    def test_stall_inserts_silence_so_sample_clock_stays_wallclock_aligned(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        ring.write(_pcm(48, 2, value=5))  # 1 ms of audio
        # 100 ms of wall time elapse but the next chunk carries only 1 ms.
        clock.advance(100.0)
        ring.write(_pcm(48, 2, value=6))
        # ~100 ms should have been padded with silence ahead of the second chunk.
        assert ring.padded_frames == pytest.approx(48_000 * 0.099, rel=0.05)
        assert ring.frames_written >= 48 + int(48_000 * 0.099)

    def test_small_jitter_below_threshold_does_not_pad(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        ring.write(_pcm(48, 2))
        clock.advance(1.0)  # 1 ms drift, under the 30 ms gap threshold
        ring.write(_pcm(48, 2))
        assert ring.padded_frames == 0


class TestDrift:
    def test_sustained_rate_error_over_the_window_reports_drift(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        # Deliver ~5% too few frames for the elapsed wall time, over > 10 s.
        for _ in range(200):
            clock.advance(50.0)  # 50 ms
            ring.write(_pcm(int(48_000 * 0.050 * 0.95), 2))
        assert ring.drift_detected() is True

    def test_nominal_delivery_reports_no_drift(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        for _ in range(200):
            clock.advance(50.0)
            ring.write(_pcm(48_000 * 50 // 1000, 2))
        assert ring.drift_detected() is False


class TestEpoch:
    def test_restart_bumps_epoch_and_clears_the_ring(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        ring.write(_pcm(1_000, 2))
        ring.restart()
        assert ring.epoch == 1
        assert ring.frames_written == 0
        assert ring.live_span() == (0, 0)

    def test_a_window_from_a_prior_epoch_is_rejected(self):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=48_000, channels=2), clock=clock)
        ring.write(_pcm(1_000, 2))
        epoch0 = ring.epoch
        ring.restart()
        ring.write(_pcm(1_000, 2))
        with pytest.raises(WindowEvicted):
            ring.read_frames(0, 10, epoch=epoch0)
