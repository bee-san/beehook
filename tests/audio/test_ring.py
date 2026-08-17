"""Ring buffer unit tests (plan Part 7 + 10.2 audio row).

All timed semantics run on ``FakeClock`` so the sample clock, gap-fill, drift
detection, epoch handling, and eviction are deterministic without a device.
"""

from __future__ import annotations

import builtins
import struct
import threading

import pytest

import beehook.audio.ring as ring_module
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

    @pytest.mark.parametrize(
        ("rate", "channels"),
        [(8_000, 1), (44_100, 2), (192_000, 8)],
    )
    def test_accepts_supported_format_boundaries(self, rate: int, channels: int):
        assert AudioFormat(rate=rate, channels=channels).bytes_per_frame == channels * 2

    @pytest.mark.parametrize("rate", [1, 7_999, 192_001, 2**63])
    def test_rejects_rates_outside_the_supported_range(self, rate: int):
        with pytest.raises(ValueError, match="rate"):
            AudioFormat(rate=rate, channels=2)

    @pytest.mark.parametrize("channels", [9, 64, 2**31])
    def test_rejects_channels_outside_the_supported_range(self, channels: int):
        with pytest.raises(ValueError, match="channels"):
            AudioFormat(rate=48_000, channels=channels)

    @pytest.mark.parametrize(
        ("rate", "channels", "bits"),
        [(48_000.0, 2, 16), (48_000, True, 16), (48_000, 2, True)],
    )
    def test_rejects_non_integer_format_fields(self, rate, channels, bits):
        with pytest.raises(ValueError):
            AudioFormat(rate=rate, channels=channels, bits=bits)


class TestCapacity:
    def test_capacity_frames_is_ring_seconds_times_rate(self):
        ring = RingBuffer(_fmt(rate=44_100, channels=2), clock=FakeClock())
        assert ring.capacity_frames == RING_SECONDS * 44_100

    def test_starts_empty_with_zero_frames_written(self):
        ring = RingBuffer(_fmt(), clock=FakeClock())
        assert ring.frames_written == 0
        assert ring.epoch == 0

    def test_rejects_capacity_larger_than_the_fixed_ring_limit(self):
        with pytest.raises(ValueError, match="ring_seconds"):
            RingBuffer(_fmt(rate=8_000, channels=1), clock=FakeClock(), ring_seconds=RING_SECONDS + 1)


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
        fmt = AudioFormat(rate=8_000, channels=1, bits=16)
        ring = RingBuffer(fmt, clock=FakeClock(), ring_seconds=1)
        ring.write(_pcm(6_000, 1, value=1))
        ring.write(_pcm(6_000, 1, value=2))
        lo, hi = ring.live_span()
        assert lo == 4_000 and hi == 12_000
        tail = ring.read_frames(6_000, 6_000)
        assert tail == _pcm(6_000, 1, value=2)

    def test_reading_an_evicted_window_raises_window_evicted(self):
        fmt = AudioFormat(rate=8_000, channels=1, bits=16)
        ring = RingBuffer(fmt, clock=FakeClock(), ring_seconds=1)
        ring.write(_pcm(12_000, 1, value=1))
        with pytest.raises(WindowEvicted):
            ring.read_frames(0, 3_000)

    def test_reader_cannot_observe_published_count_before_pcm_copy_finishes(self):
        copy_entered = threading.Event()
        release_copy = threading.Event()
        reader_finished = threading.Event()

        class BlockingBuffer(bytearray):
            def __setitem__(self, key, value):
                copy_entered.set()
                assert release_copy.wait(2.0)
                return super().__setitem__(key, value)

        ring = RingBuffer(
            _fmt(rate=8_000, channels=1),
            clock=FakeClock(),
            ring_seconds=1,
        )
        ring._buffer = BlockingBuffer(len(ring._buffer))
        expected = _pcm(4, 1, value=123)
        observed: list[tuple[int, bytes]] = []

        writer = threading.Thread(target=lambda: ring.write(expected))

        def read_published() -> None:
            frames = ring.frames_written
            data = ring.read_frames(0, frames) if frames else b""
            observed.append((frames, data))
            reader_finished.set()

        writer.start()
        assert copy_entered.wait(1.0)
        reader = threading.Thread(target=read_published)
        reader.start()
        try:
            assert not reader_finished.wait(0.1)
        finally:
            release_copy.set()
            writer.join(timeout=2.0)
            reader.join(timeout=2.0)

        assert observed == [(4, expected)]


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

    def test_long_gap_is_truncated_before_any_silence_allocation(self, monkeypatch):
        clock = FakeClock(0.0)
        ring = RingBuffer(_fmt(rate=8_000, channels=1), clock=clock, ring_seconds=1)
        ring.write(_pcm(8, 1))
        requested: list[int] = []

        def guarded_bytes(value=b"", *args, **kwargs):
            if isinstance(value, int):
                requested.append(value)
                if value > ring.capacity_frames * ring.fmt.bytes_per_frame:
                    raise AssertionError("silence allocation exceeded ring capacity")
            return builtins.bytes(value, *args, **kwargs)

        monkeypatch.setattr(ring_module, "bytes", guarded_bytes, raising=False)
        clock.advance(1_000_000_000.0)
        ring.write(_pcm(8, 1))

        assert ring.padded_frames <= ring.capacity_frames
        assert ring.frames_written <= 8 + ring.capacity_frames + 8
        assert not requested or max(requested) <= ring.capacity_frames * ring.fmt.bytes_per_frame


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
