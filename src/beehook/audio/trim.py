"""Per-line windowing and silence trimming (plan Part 7, D15).

Text egress never waits and there is exactly one frame per committed line, so a
line ships immediately as ``status: "pending"`` and this module resolves the
audio window afterwards, off the commit path.

Window bounds (relative to the line's own commit clock ``t_line``):

    start = max(t_line - head_pad_ms, t_prev)     # never reach into the prior voice
    end   = min(t_next, t_line + max_clip_ms)      # whichever bound arrives first

The cut is triggered on the *sample* clock, not wall time — ``ready_to_cut``
waits until ``frames_written >= frame_at(end) + tail_pad_ms``, so a stalled or
padded stream delays the cut instead of producing a short clip.

Trimming operates on 20 ms peak-dBFS frames, head and tail only. Interior quiet
is preserved (a mid-line pause is part of the delivery). A single threshold
would chatter, so the gate opens at ``OPEN_DB``, closes only after
``CLOSE_HOLD_MS`` continuously below ``CLOSE_DB``, and ``KEEP_MS`` of trimmed
silence is retained on each side so the attack is not clipped. A clip shorter
than ``min_clip_ms`` after trimming is discarded — a clip of silence is worse
than no clip because it looks like a working feature.

The five settings (``enabled``, ``head_pad_ms``, ``tail_pad_ms``, ``max_clip_ms``,
``min_clip_ms``) are host-global; every value below is a detector constant that
belongs in code where a change is reviewed and tested (plan Part 7 split table).
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

from .ring import AudioFormat, RingBuffer

# Detector / encoder / disk constants — NOT settings (plan Part 7).
FRAME_MS = 20
OPEN_DB = -40.0
CLOSE_DB = -50.0
CLOSE_HOLD_MS = 300
KEEP_MS = 50

_SILENCE_FLOOR_DB = -120.0


@dataclass(frozen=True, slots=True)
class AudioSettings:
    """The complete host-global ``[audio]`` surface — five knobs (plan Part 7)."""

    enabled: bool = True
    head_pad_ms: int = 150
    tail_pad_ms: int = 400
    max_clip_ms: int = 20_000
    min_clip_ms: int = 250

    def __post_init__(self) -> None:
        for name in ("head_pad_ms", "tail_pad_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer")
        for name in ("max_clip_ms", "min_clip_ms"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(self.enabled, bool):
            raise ValueError("enabled must be a bool")

    def with_profile_enabled(self, profile_enabled: bool) -> AudioSettings:
        """Fold a profile's only audio field: a profile may disable, never enable.

        A profile setting ``enabled = false`` wins over the host default; a host
        that already disabled audio is never re-enabled by a profile.
        """
        from dataclasses import replace

        return replace(self, enabled=self.enabled and bool(profile_enabled))


@dataclass(frozen=True, slots=True)
class WindowBounds:
    """A line's requested audio window in the same clock as the commit stamps."""

    start_ms: float
    end_ms: float


@dataclass(frozen=True, slots=True)
class TrimResult:
    """Trimmed PCM plus the facts the egress ``audio`` object needs."""

    pcm: bytes
    duration_ms: float
    trimmed: bool


def compute_window(
    *,
    t_line_ms: float,
    settings: AudioSettings,
    t_prev_ms: float | None,
    t_next_ms: float | None,
) -> WindowBounds:
    """Return the ring window for a line, clamped by its neighbours (plan Part 7)."""
    start = t_line_ms - settings.head_pad_ms
    if t_prev_ms is not None:
        start = max(start, t_prev_ms)
    end = t_line_ms + settings.max_clip_ms
    if t_next_ms is not None:
        end = min(end, t_next_ms)
    if end < start:
        end = start
    return WindowBounds(start_ms=start, end_ms=end)


def ready_to_cut(ring: RingBuffer, window: WindowBounds, settings: AudioSettings) -> bool:
    """True once the ring has filled past ``end`` plus ``tail_pad_ms``.

    The comparison is on the sample clock via ``frame_at`` so a stalled stream
    delays the cut rather than yielding a truncated clip.
    """
    tail_frames = ring.fmt.frames_for_ms(settings.tail_pad_ms)
    needed = ring.project_frame(window.end_ms) + tail_frames
    return ring.frames_written >= needed


def _peak_dbfs(frame_pcm: bytes, channels: int) -> float:
    if not frame_pcm:
        return _SILENCE_FLOOR_DB
    samples = struct.unpack("<" + "h" * (len(frame_pcm) // 2), frame_pcm)
    peak = max((abs(s) for s in samples), default=0)
    if peak == 0:
        return _SILENCE_FLOOR_DB
    return 20.0 * math.log10(peak / 32767.0)


def trim_silence(pcm: bytes, fmt: AudioFormat, settings: AudioSettings) -> TrimResult:
    """Trim leading/trailing silence with a hysteresis gate (plan Part 7).

    Returns an empty clip when the audio is all silence or the trimmed length is
    below ``min_clip_ms`` — the line still commits, this only decides the clip.
    """
    bpf = fmt.bytes_per_frame
    frame_bytes = fmt.frames_for_ms(FRAME_MS) * bpf
    if frame_bytes == 0 or len(pcm) < frame_bytes:
        return TrimResult(b"", 0.0, trimmed=bool(pcm))

    n_frames = len(pcm) // frame_bytes
    levels = [
        _peak_dbfs(pcm[i * frame_bytes : (i + 1) * frame_bytes], fmt.channels)
        for i in range(n_frames)
    ]

    open_idx = _first_open(levels)
    if open_idx is None:
        return TrimResult(b"", 0.0, trimmed=True)  # all silence
    close_idx = _last_close(levels)

    keep_frames = max(1, KEEP_MS // FRAME_MS)
    lo = max(0, open_idx - keep_frames)
    hi = min(n_frames, close_idx + 1 + keep_frames)
    trimmed = lo > 0 or hi < n_frames

    clip = pcm[lo * frame_bytes : hi * frame_bytes]
    duration_ms = (len(clip) // bpf) * 1000.0 / fmt.rate
    if duration_ms < settings.min_clip_ms:
        return TrimResult(b"", 0.0, trimmed=True)
    return TrimResult(clip, duration_ms, trimmed=trimmed)


def _first_open(levels: list[float]) -> int | None:
    for index, level in enumerate(levels):
        if level >= OPEN_DB:
            return index
    return None


def _last_close(levels: list[float]) -> int:
    """Index of the last voiced frame, tolerating dips shorter than the hold.

    Walk from the end; a trailing run below ``CLOSE_DB`` only closes the clip
    once it lasts at least ``CLOSE_HOLD_MS`` — a brief interior dip does not.
    """
    hold_frames = max(1, CLOSE_HOLD_MS // FRAME_MS)
    last_voiced = 0
    below_run = 0
    for index, level in enumerate(levels):
        if level >= CLOSE_DB:
            last_voiced = index
            below_run = 0
        else:
            below_run += 1
    # ``last_voiced`` is the final frame at or above CLOSE_DB; anything after it
    # is a trailing below-threshold run and is trimmed regardless of the hold
    # (the hold matters only for interior dips, which sit before last_voiced and
    # are therefore retained). Guard against a run shorter than the hold that
    # ends the buffer being treated as closed prematurely: keep it if short.
    trailing = len(levels) - 1 - last_voiced
    if 0 < trailing < hold_frames:
        return len(levels) - 1
    return last_voiced
