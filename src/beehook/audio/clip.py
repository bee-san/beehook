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

import stat
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import BinaryIO

from ._filesystem import (
    direct_child,
    is_reparse,
    is_safe_directory,
    lexical_absolute,
    open_bounded_regular,
)
from .encode import RETAIN_CLIPS, EncodedClip
from .trim import WindowBounds

_CONTENT_TYPES = {"opus": "audio/ogg", "wav": "audio/wav"}
MAX_CLIP_STORE_ENTRIES = RETAIN_CLIPS
# A default 20-second 48 kHz stereo s16le WAV is under 4 MiB. Keeping twice
# that amount supports headers and modest format variation while bounding four
# concurrent HTTP reads to 32 MiB before socket buffers.
MAX_CLIP_RESPONSE_BYTES = 8 * 1024 * 1024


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
class ClipHttpStream:
    """A bounded, already-validated clip descriptor for streaming HTTP."""

    status: int
    handle: BinaryIO | None = None
    length: int = 0
    content_type: str | None = None

    def close(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None


@dataclass(slots=True)
class _Entry:
    state: ClipState
    clip: EncodedClip | None = None
    window: WindowBounds | None = None
    duration_ms: float | None = None
    trimmed: bool = False


class ClipStore:
    """Bounded, thread-safe seq->state map (single writer: the cutter task)."""

    def __init__(
        self,
        *,
        audio_dir: Path | str,
        max_entries: int = MAX_CLIP_STORE_ENTRIES,
        max_file_bytes: int = MAX_CLIP_RESPONSE_BYTES,
    ) -> None:
        if (
            isinstance(max_entries, bool)
            or not isinstance(max_entries, int)
            or not 1 <= max_entries <= MAX_CLIP_STORE_ENTRIES
        ):
            raise ValueError(
                f"max_entries must be an integer from 1 through {MAX_CLIP_STORE_ENTRIES}"
            )
        if (
            isinstance(max_file_bytes, bool)
            or not isinstance(max_file_bytes, int)
            or not 1 <= max_file_bytes <= MAX_CLIP_RESPONSE_BYTES
        ):
            raise ValueError(
                f"max_file_bytes must be an integer from 1 through {MAX_CLIP_RESPONSE_BYTES}"
            )
        absolute_audio_dir = lexical_absolute(audio_dir)
        if (
            absolute_audio_dir is None
            or not is_safe_directory(absolute_audio_dir, allow_missing=True)
        ):
            raise ValueError("audio_dir must not contain traversal or reparse components")
        self._audio_dir = absolute_audio_dir
        self._max_entries = max_entries
        self._max_file_bytes = max_file_bytes
        self._entries: dict[int, _Entry] = {}
        self._lock = threading.Lock()

    def mark_pending(self, seq: int) -> None:
        self._put(_int_seq(seq), _Entry(ClipState.PENDING))

    def mark_none(self, seq: int) -> None:
        self._put(_int_seq(seq), _Entry(ClipState.NONE))

    def mark_ready(
        self,
        clip: EncodedClip,
        *,
        window: WindowBounds,
        duration_ms: float,
        trimmed: bool,
    ) -> None:
        seq = _int_seq(clip.seq)
        expected_name = f"{seq:06d}.{clip.format}"
        child = direct_child(self._audio_dir, clip.path)
        if (
            clip.format not in _CONTENT_TYPES
            or child is None
            or child.name != expected_name
            or not is_safe_directory(self._audio_dir)
        ):
            raise ValueError("clip path must be a regular file in the configured audio_dir")
        try:
            info = child.lstat()
        except OSError as exc:
            raise ValueError(
                "clip path must be a regular file in the configured audio_dir"
            ) from exc
        if (
            stat.S_ISLNK(info.st_mode)
            or is_reparse(info)
            or not stat.S_ISREG(info.st_mode)
        ):
            raise ValueError("clip path must be a regular file in the configured audio_dir")
        self._put(
            seq,
            _Entry(
                ClipState.READY,
                clip=clip,
                window=window,
                duration_ms=duration_ms,
                trimmed=trimmed,
            ),
        )

    def state(self, seq: int) -> ClipState:
        with self._lock:
            entry = self._entries.get(_int_seq(seq))
        return entry.state if entry is not None else ClipState.NONE

    def entry(self, seq: int) -> _Entry | None:
        with self._lock:
            return self._entries.get(_int_seq(seq))

    def serve(self, seq: int) -> ClipHttpResult:
        stream = self.open_for_http(seq)
        if stream.status != 200 or stream.handle is None:
            return ClipHttpResult(stream.status)
        try:
            with stream.handle:
                body = stream.handle.read(self._max_file_bytes + 1)
        except Exception:  # noqa: BLE001 - clip I/O stays a 404
            return ClipHttpResult(404)
        finally:
            stream.handle = None
        if len(body) > self._max_file_bytes:
            return ClipHttpResult(404)
        return ClipHttpResult(
            200,
            body=body,
            content_type=stream.content_type,
        )

    def open_for_http(self, seq: int) -> ClipHttpStream:
        """Open one ready clip without following any path component."""
        with self._lock:
            entry = self._entries.get(_int_seq(seq))
        if entry is None or entry.state is ClipState.NONE:
            return ClipHttpStream(404)
        if entry.state is ClipState.PENDING:
            return ClipHttpStream(202)
        clip = entry.clip
        if clip is None:
            return ClipHttpStream(404)
        opened = open_bounded_regular(
            self._audio_dir,
            clip.path.name,
            self._max_file_bytes,
        )
        if opened is None:
            return ClipHttpStream(404)
        handle, length = opened
        return ClipHttpStream(
            200,
            handle=handle,
            length=length,
            content_type=_CONTENT_TYPES.get(
                clip.format,
                "application/octet-stream",
            ),
        )

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    def _put(self, seq: int, entry: _Entry) -> None:
        with self._lock:
            self._entries[seq] = entry
            while len(self._entries) > self._max_entries:
                oldest = next(iter(self._entries))
                del self._entries[oldest]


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
