"""Windowing + silence-trim unit tests (plan Part 7, 10.2 audio row).

Pure functions over synthetic PCM and a :class:`RingBuffer` on a ``FakeClock``:
the window bounds honour ``head_pad_ms``/``tail_pad_ms`` and the prev/next-line
clamps, the cut trigger compares on the sample clock, and the hysteresis gate
trims head/tail silence while retaining interior quiet.
"""

from __future__ import annotations

import math
import struct

import pytest

from beehook.audio.ring import AudioFormat, RingBuffer
from beehook.audio.trim import (
    AudioSettings,
    WindowBounds,
    compute_window,
    ready_to_cut,
    trim_silence,
)
from beehook.clock import FakeClock


def _fmt(rate: int = 48_000, channels: int = 1) -> AudioFormat:
    return AudioFormat(rate=rate, channels=channels, bits=16)


def _tone(fmt: AudioFormat, ms: float, *, dbfs: float) -> bytes:
    """Interleaved s16le sine at ``dbfs`` peak, ``ms`` long."""
    amp = 0.0 if dbfs <= -120 else (10 ** (dbfs / 20.0)) * 32767.0
    frames = fmt.frames_for_ms(ms)
    out = bytearray()
    for i in range(frames):
        sample = int(amp * math.sin(2 * math.pi * 440.0 * i / fmt.rate))
        out += struct.pack("<" + "h" * fmt.channels, *([sample] * fmt.channels))
    return bytes(out)


def _silence(fmt: AudioFormat, ms: float) -> bytes:
    return b"\x00\x00" * (fmt.frames_for_ms(ms) * fmt.channels)


class TestAudioSettings:
    def test_defaults_match_the_plan(self):
        s = AudioSettings()
        assert s.enabled is True
        assert s.head_pad_ms == 150
        assert s.tail_pad_ms == 400
        assert s.max_clip_ms == 20_000
        assert s.min_clip_ms == 250

    def test_a_profile_may_only_disable(self):
        assert AudioSettings().with_profile_enabled(False).enabled is False
        # Enabling in a profile never overrides a host that disabled audio.
        assert AudioSettings(enabled=False).with_profile_enabled(True).enabled is False

    def test_rejects_negative_pads(self):
        with pytest.raises(ValueError):
            AudioSettings(head_pad_ms=-1)
        with pytest.raises(ValueError):
            AudioSettings(min_clip_ms=0)


class TestComputeWindow:
    def test_start_backs_off_by_head_pad(self):
        s = AudioSettings(head_pad_ms=150, max_clip_ms=20_000)
        w = compute_window(t_line_ms=5_000.0, settings=s, t_prev_ms=None, t_next_ms=None)
        assert w.start_ms == pytest.approx(4_850.0)

    def test_start_never_reaches_into_the_previous_line(self):
        s = AudioSettings(head_pad_ms=150)
        w = compute_window(t_line_ms=5_000.0, settings=s, t_prev_ms=4_900.0, t_next_ms=None)
        assert w.start_ms == 4_900.0  # prev-line clamp beats the head pad

    def test_end_is_capped_by_max_clip(self):
        s = AudioSettings(max_clip_ms=2_000)
        w = compute_window(t_line_ms=1_000.0, settings=s, t_prev_ms=None, t_next_ms=None)
        assert w.end_ms == pytest.approx(3_000.0)

    def test_end_is_clamped_to_the_next_line_when_it_arrives_first(self):
        s = AudioSettings(max_clip_ms=20_000)
        w = compute_window(t_line_ms=1_000.0, settings=s, t_prev_ms=None, t_next_ms=1_500.0)
        assert w.end_ms == 1_500.0


class TestReadyToCut:
    def test_not_ready_until_ring_fills_past_end_plus_tail_pad(self):
        clock = FakeClock(0.0)
        fmt = _fmt(rate=48_000, channels=1)
        ring = RingBuffer(fmt, clock=clock)
        s = AudioSettings(tail_pad_ms=400)
        window = WindowBounds(start_ms=0.0, end_ms=1_000.0)
        # 1 s of audio arrives over 1 s of wall time; end+tail = 1400 ms unfilled.
        clock.advance(1_000.0)
        ring.write(_silence(fmt, 1_000.0))
        assert ready_to_cut(ring, window, s) is False
        # 0.5 s more fills past end (1000) + tail_pad (400) = 1400 ms.
        clock.advance(500.0)
        ring.write(_silence(fmt, 500.0))
        assert ready_to_cut(ring, window, s) is True


class TestTrimSilence:
    def test_trims_leading_and_trailing_silence_keeps_the_voice(self):
        fmt = _fmt(rate=48_000, channels=1)
        pcm = _silence(fmt, 500.0) + _tone(fmt, 1_000.0, dbfs=-6) + _silence(fmt, 500.0)
        result = trim_silence(pcm, fmt, AudioSettings())
        assert result.trimmed is True
        voiced_ms = result.duration_ms
        # ~1000 ms voice + a small KEEP_MS margin each side; well under the 2 s input.
        assert 1_000.0 <= voiced_ms <= 1_200.0

    def test_interior_quiet_is_never_removed(self):
        fmt = _fmt(rate=48_000, channels=1)
        pcm = (
            _tone(fmt, 300.0, dbfs=-6)
            + _silence(fmt, 200.0)  # a natural pause mid-line
            + _tone(fmt, 300.0, dbfs=-6)
        )
        result = trim_silence(pcm, fmt, AudioSettings())
        # The interior 200 ms pause is retained: total >= 800 ms.
        assert result.duration_ms >= 800.0

    def test_all_silence_yields_no_clip(self):
        fmt = _fmt(rate=48_000, channels=1)
        result = trim_silence(_silence(fmt, 2_000.0), fmt, AudioSettings())
        assert result.pcm == b""
        assert result.duration_ms == 0.0

    def test_below_min_clip_after_trim_yields_no_clip(self):
        fmt = _fmt(rate=48_000, channels=1)
        # 100 ms of voice, min_clip_ms default 250 -> discarded.
        pcm = _silence(fmt, 500.0) + _tone(fmt, 100.0, dbfs=-6) + _silence(fmt, 500.0)
        result = trim_silence(pcm, fmt, AudioSettings(min_clip_ms=250))
        assert result.pcm == b""

    def test_hysteresis_does_not_close_on_a_brief_dip(self):
        fmt = _fmt(rate=48_000, channels=1)
        # voice, a 100 ms dip (< CLOSE_HOLD_MS 300), voice -> stays open across it.
        pcm = (
            _tone(fmt, 400.0, dbfs=-6)
            + _silence(fmt, 100.0)
            + _tone(fmt, 400.0, dbfs=-6)
        )
        result = trim_silence(pcm, fmt, AudioSettings())
        assert result.duration_ms >= 900.0
