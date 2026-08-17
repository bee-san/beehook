"""The clip store and the ``beehook.audio`` egress object (plan Parts 7/8).

``GET /clip/{seq}`` is served from this in-memory ``seq -> state`` map, never by
joining a filesystem path from request input — ``seq`` is an integer key looked
up here (plan Part 8 HTTP surface). The three states map to the frozen contract::

    pending -> 202 (empty body)   ready -> 200 (body + Content-Type)   else -> 404

``404`` covers unknown, never-captured, failed, and evicted sequences alike; a
``ready`` clip whose file was deleted by the retention sweep serves ``404`` too,
so there is no state that means "gone but once existed".

The store never blocks a text commit: a line ships immediately carrying the
``audio`` object (``pending`` or ``none``), and the cutter later flips the state.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .encode import EncodedClip
from .trim import WindowBounds

_CONTENT_TYPES = {"opus": "audio/ogg", "wav": "audio/wav"}


class ClipState(str, Enum):
    NONE = "none"
    PENDING = "pending"
    READY = "ready"


@dataclass(frozen=True, slots=True)
class ClipHttpResult:
    """One ``GET /clip/{seq}`` response: status + optional body/content-type."""

    status: int
    body: bytes | None = None
    content_type: str | None = None


@dataclass(slots=True)
class _Entry:
    state: ClipState
    clip: EncodedClip | None = None
    window: WindowBounds | None = None
    duration_ms: float | None = None
    trimmed: bool = False


class ClipStore:
    """Thread-safe-enough seq->state map (single writer: the cutter task)."""

    def __init__(self) -> None:
        self._entries: dict[int, _Entry] = {}

    def mark_pending(self, seq: int) -> None:
        self._entries[_int_seq(seq)] = _Entry(ClipState.PENDING)

    def mark_none(self, seq: int) -> None:
        self._entries[_int_seq(seq)] = _Entry(ClipState.NONE)

    def mark_ready(
        self,
        clip: EncodedClip,
        *,
        window: WindowBounds,
        duration_ms: float,
        trimmed: bool,
    ) -> None:
        self._entries[_int_seq(clip.seq)] = _Entry(
            ClipState.READY,
            clip=clip,
            window=window,
            duration_ms=duration_ms,
            trimmed=trimmed,
        )

    def state(self, seq: int) -> ClipState:
        entry = self._entries.get(_int_seq(seq))
        return entry.state if entry is not None else ClipState.NONE

    def entry(self, seq: int) -> _Entry | None:
        return self._entries.get(_int_seq(seq))

    def serve(self, seq: int) -> ClipHttpResult:
        entry = self._entries.get(_int_seq(seq))
        if entry is None or entry.state is ClipState.NONE:
            return ClipHttpResult(404)
        if entry.state is ClipState.PENDING:
            return ClipHttpResult(202)
        clip = entry.clip
        if clip is None:
            return ClipHttpResult(404)
        try:
            body = clip.path.read_bytes()
        except OSError:
            # Evicted by retention or otherwise gone: indistinguishable 404.
            return ClipHttpResult(404)
        return ClipHttpResult(200, body=body, content_type=_CONTENT_TYPES.get(clip.format, "application/octet-stream"))


def _int_seq(seq: object) -> int:
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise TypeError("clip seq must be an int; no path is joined from request input")
    return seq


def audio_object(
    *,
    seq: int,
    base_url: str,
    state: ClipState,
    fmt: str | None = None,
    duration_ms: float | None = None,
    window: WindowBounds | None = None,
    trimmed: bool = False,
    captured_at_ms: float = 0.0,
) -> dict:
    """Build the ``beehook.audio`` egress object for a committed line (plan Part 8).

    ``none`` carries only ``status`` (no ``url``/``format``/…). ``pending`` and
    ``ready`` carry the ``GET /clip/{seq}`` url; ``ready`` adds ``format``,
    ``duration_ms``, the cut ``window`` relative to ``captured_at``, and
    ``trimmed``.
    """
    if state is ClipState.NONE:
        return {"status": "none"}
    obj: dict = {"url": f"{base_url}/clip/{seq}", "status": state.value}
    if state is ClipState.PENDING:
        obj["duration_ms"] = None
        return obj
    obj["format"] = fmt
    obj["duration_ms"] = duration_ms
    if window is not None:
        obj["window"] = {
            "start_ms": window.start_ms - captured_at_ms,
            "end_ms": window.end_ms - captured_at_ms,
        }
    obj["trimmed"] = trimmed
    return obj
