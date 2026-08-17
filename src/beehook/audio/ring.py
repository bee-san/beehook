"""The audio ring buffer and its monotonic frame clock (plan Part 7, D15).

A single fixed, preallocated ``bytearray`` holds ``RING_SECONDS`` of interleaved
s16le PCM in whatever ``rate``/``channels`` the helper declared. One writer
thread (``capture.py``) appends frame-aligned chunks; many readers cut windows
by absolute frame index (``trim.py``).

The clock is ``frames_written`` — a monotonic 64-bit count of frames accepted
into the ring, i.e. the audio stream's own sample count, never wall-clock
(plan Part 7: "an NTP step or a DST-adjacent clock correction silently offsets
every clip by seconds with no error anywhere"). Wall-clock line timestamps map
onto it through a single anchor ``(frames_written, now_ms)`` re-stamped on every
chunk:

    frame_at(t) = anchor_frames + round((t - anchor_ms) * rate / 1000)

clamped to the live span. Commit timestamps therefore compare on the sample
clock, so a stalled or padded stream delays a cut instead of producing a short
clip.

This module is pure and device-free: it takes a :class:`~beehook.clock.Clock`
so every timed behaviour (gap-fill, drift, epoch) is deterministic on
``FakeClock`` in tests.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

from ..clock import Clock

RING_SECONDS = 60
_BITS = 16
# Insert silence when a chunk's wall arrival implies more elapsed time than the
# frames it carries, by more than this many milliseconds (plan Part 7 table).
_GAP_THRESHOLD_MS = 30.0
# Report drift when the implied rate over a trailing window differs from nominal
# by more than this fraction (plan Part 7 table: > 2%).
_DRIFT_TOLERANCE = 0.02
_DRIFT_WINDOW_MS = 10_000.0


class WindowEvicted(Exception):
    """A requested frame window is no longer (or was never) in the ring.

    Raised for a window whose start precedes the live span, and for a window
    tagged with an epoch older than the ring's current epoch — never splice
    epochs, or a line gets a clip from a different scene (plan Part 7).
    """


@dataclass(frozen=True, slots=True)
class AudioFormat:
    """The PCM format the helper declared on its first ``format`` stderr line.

    The process-loopback virtual device does not negotiate format the way a real
    endpoint does, so the helper opens an explicit ``WAVEFORMATEX`` and the host
    believes the helper rather than a hard-coded constant (plan Part 7).
    """

    rate: int
    channels: int
    bits: int = _BITS

    def __post_init__(self) -> None:
        if isinstance(self.rate, bool) or not isinstance(self.rate, int) or self.rate <= 0:
            raise ValueError("rate must be a positive integer")
        if isinstance(self.channels, bool) or not isinstance(self.channels, int) or self.channels <= 0:
            raise ValueError("channels must be a positive integer")
        if self.bits != _BITS:
            raise ValueError("only s16le PCM is supported")

    @property
    def bytes_per_frame(self) -> int:
        return self.channels * (self.bits // 8)

    def frames_for_ms(self, ms: float) -> int:
        return round(ms * self.rate / 1000.0)


class RingBuffer:
    """Fixed-capacity PCM ring keyed by a monotonic frame count.

    Not thread-safe by itself; ``capture.py`` owns the single writer thread and
    holds a lock long enough to copy a ``memoryview`` slice for readers.
    """

    def __init__(
        self,
        fmt: AudioFormat,
        *,
        clock: Clock,
        ring_seconds: int = RING_SECONDS,
    ) -> None:
        if isinstance(ring_seconds, bool) or not isinstance(ring_seconds, int) or ring_seconds <= 0:
            raise ValueError("ring_seconds must be a positive integer")
        self._fmt = fmt
        self._clock = clock
        self._capacity_frames = ring_seconds * fmt.rate
        self._bpf = fmt.bytes_per_frame
        self._buffer = bytearray(self._capacity_frames * self._bpf)
        self._frames_written = 0
        self._epoch = 0
        self._padded_frames = 0
        # Anchor mapping wall time to the sample clock, re-stamped every chunk.
        self._anchor_frames = 0
        self._anchor_ms = clock.now_ms()
        # Trailing (elapsed_ms, real_frames) samples for drift estimation. Only
        # frames actually delivered by the stream count — gap-fill padding is
        # excluded, so a stalled stream reads as a gap, not as drift.
        self._drift_samples: deque[tuple[float, int]] = deque()
        self._drift_ms = 0.0
        self._drift_frames = 0

    # -- geometry ---------------------------------------------------------

    @property
    def fmt(self) -> AudioFormat:
        return self._fmt

    @property
    def capacity_frames(self) -> int:
        return self._capacity_frames

    @property
    def frames_written(self) -> int:
        return self._frames_written

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def padded_frames(self) -> int:
        return self._padded_frames

    def live_span(self) -> tuple[int, int]:
        """Absolute ``[oldest, newest)`` frame indices currently in the ring."""
        oldest = max(0, self._frames_written - self._capacity_frames)
        return (oldest, self._frames_written)

    # -- writing ----------------------------------------------------------

    def write(self, pcm: bytes) -> None:
        """Append frame-aligned PCM, gap-filling silence to stay wall-aligned."""
        if len(pcm) % self._bpf != 0:
            raise ValueError("pcm length must be a whole number of frames")
        now = self._clock.now_ms()
        frames = len(pcm) // self._bpf

        # Gap-fill: if wall time says more should have arrived than we hold, pad
        # silence ahead of this chunk so the sample clock stays wall-aligned.
        elapsed_ms = now - self._anchor_ms
        expected = self._fmt.frames_for_ms(elapsed_ms)
        produced = self._frames_written - self._anchor_frames
        deficit = expected - produced - frames
        if deficit > 0 and elapsed_ms - (produced + frames) * 1000.0 / self._fmt.rate > _GAP_THRESHOLD_MS:
            self._append(bytes(deficit * self._bpf))
            self._padded_frames += deficit

        self._append(pcm)

        # Record a drift sample over real delivered frames (padding excluded),
        # then evict samples older than the trailing window.
        self._drift_samples.append((elapsed_ms, frames))
        self._drift_ms += elapsed_ms
        self._drift_frames += frames
        while self._drift_ms - self._drift_samples[0][0] >= _DRIFT_WINDOW_MS:
            old_ms, old_frames = self._drift_samples.popleft()
            self._drift_ms -= old_ms
            self._drift_frames -= old_frames

        self._anchor_frames = self._frames_written
        self._anchor_ms = now

    def _append(self, data: bytes) -> None:
        if not data:
            return
        frames = len(data) // self._bpf
        start_frame = self._frames_written
        self._frames_written += frames
        capacity_bytes = len(self._buffer)
        # Only the last capacity worth of bytes can survive; drop the head of an
        # oversized single write.
        if len(data) >= capacity_bytes:
            self._buffer[:] = data[-capacity_bytes:]
            return
        offset = (start_frame * self._bpf) % capacity_bytes
        end = offset + len(data)
        if end <= capacity_bytes:
            self._buffer[offset:end] = data
        else:
            first = capacity_bytes - offset
            self._buffer[offset:] = data[:first]
            self._buffer[: end - capacity_bytes] = data[first:]

    # -- sample clock -----------------------------------------------------

    def frame_at(self, t_ms: float) -> int:
        """Map a wall-clock millisecond to an absolute frame index, clamped."""
        return self._clamp_frame(self.project_frame(t_ms))

    def project_frame(self, t_ms: float) -> int:
        """Map a wall-clock millisecond to an absolute frame index, unclamped.

        Used by the cut trigger, which must compare a *future* target frame for
        ``end`` against ``frames_written`` — clamping to the live span there
        would make the trigger fire the moment the target passes ``end`` even
        before ``tail_pad`` has filled.
        """
        return self._anchor_frames + round((t_ms - self._anchor_ms) * self._fmt.rate / 1000.0)

    def _clamp_frame(self, raw: int) -> int:
        lo, hi = self.live_span()
        return max(lo, min(raw, hi))

    def drift_detected(self) -> bool:
        # Require nearly a full trailing window before judging drift, so a short
        # warm-up burst cannot trip a false positive.
        if self._drift_ms < _DRIFT_WINDOW_MS * 0.5 or self._drift_ms <= 0:
            return False
        implied_rate = self._drift_frames * 1000.0 / self._drift_ms
        return abs(implied_rate - self._fmt.rate) / self._fmt.rate > _DRIFT_TOLERANCE

    # -- reading ----------------------------------------------------------

    def read_frames(self, start_frame: int, frames: int, *, epoch: int | None = None) -> bytes:
        """Copy ``frames`` frames starting at absolute ``start_frame``.

        Raises :class:`WindowEvicted` when the window predates the live span or
        carries a stale epoch — audio for it is simply never produced (D12).
        """
        if epoch is not None and epoch != self._epoch:
            raise WindowEvicted(
                f"window epoch {epoch} != current epoch {self._epoch}; never splice epochs"
            )
        if frames <= 0:
            return b""
        lo, hi = self.live_span()
        if start_frame < lo or start_frame + frames > hi:
            raise WindowEvicted(
                f"window [{start_frame}, {start_frame + frames}) outside live span [{lo}, {hi})"
            )
        capacity_bytes = len(self._buffer)
        offset = (start_frame * self._bpf) % capacity_bytes
        size = frames * self._bpf
        end = offset + size
        if end <= capacity_bytes:
            return bytes(self._buffer[offset:end])
        first = capacity_bytes - offset
        return bytes(self._buffer[offset:]) + bytes(self._buffer[: size - first])

    # -- epoch ------------------------------------------------------------

    def restart(self) -> None:
        """Bump the epoch and clear the ring (helper restart / device change)."""
        self._epoch += 1
        self._frames_written = 0
        self._padded_frames = 0
        self._anchor_frames = 0
        self._anchor_ms = self._clock.now_ms()
        self._drift_samples.clear()
        self._drift_ms = 0.0
        self._drift_frames = 0
        for index in range(len(self._buffer)):
            self._buffer[index] = 0
