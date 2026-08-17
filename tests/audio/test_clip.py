"""Clip store + audio-egress-object unit tests (plan Parts 7/8, 10.2 http row).

The store is the authority behind ``GET /clip/{seq}``: ``202`` while pending,
``200`` with the body when ready, ``404`` for unknown/failed/evicted — no
distinction between them, and never a filesystem path joined from request input
(``seq`` is an integer key). It also produces the ``beehook.audio`` object with
``ready``/``pending``/``none`` semantics.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from beehook.audio.clip import (
    ClipHttpResult,
    ClipState,
    ClipStore,
    audio_object,
)
from beehook.audio.encode import EncodedClip
from beehook.audio.trim import WindowBounds


def _encoded(tmp_path: Path, seq: int, fmt: str = "opus") -> EncodedClip:
    path = tmp_path / f"{seq:06d}.{fmt}"
    path.write_bytes(b"OggS-body" if fmt == "opus" else b"RIFF-body")
    return EncodedClip(seq=seq, path=path, format=fmt)


class TestClipStorePendingReadyNone:
    def test_unknown_seq_is_404(self):
        store = ClipStore()
        result = store.serve(999)
        assert result.status == 404
        assert result.body is None

    def test_mark_pending_then_serve_is_202(self):
        store = ClipStore()
        store.mark_pending(5)
        result = store.serve(5)
        assert result.status == 202
        assert result.body is None

    def test_mark_ready_serves_200_with_body_and_content_type(self, tmp_path: Path):
        store = ClipStore()
        store.mark_pending(5)
        store.mark_ready(_encoded(tmp_path, 5, "opus"), window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=True)
        result = store.serve(5)
        assert result.status == 200
        assert result.body == b"OggS-body"
        assert result.content_type == "audio/ogg"

    def test_wav_ready_has_wav_content_type(self, tmp_path: Path):
        store = ClipStore()
        store.mark_ready(_encoded(tmp_path, 6, "wav"), window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=False)
        assert store.serve(6).content_type == "audio/wav"

    def test_mark_none_is_404(self):
        store = ClipStore()
        store.mark_pending(7)
        store.mark_none(7)
        assert store.serve(7).status == 404

    def test_evicted_ready_clip_becomes_404(self, tmp_path: Path):
        store = ClipStore()
        clip = _encoded(tmp_path, 8, "opus")
        store.mark_ready(clip, window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=True)
        clip.path.unlink()  # retention sweep deleted it
        assert store.serve(8).status == 404

    def test_serve_rejects_a_non_integer_key(self):
        store = ClipStore()
        with pytest.raises(TypeError):
            store.serve("../etc/passwd")  # type: ignore[arg-type]


class TestAudioObject:
    def test_none_object_carries_only_status(self):
        obj = audio_object(seq=5, base_url="http://127.0.0.1:6923", state=ClipState.NONE)
        assert obj == {"status": "none"}

    def test_pending_object_has_url_and_null_duration(self):
        obj = audio_object(seq=5, base_url="http://127.0.0.1:6923", state=ClipState.PENDING)
        assert obj["status"] == "pending"
        assert obj["url"] == "http://127.0.0.1:6923/clip/5"
        assert obj["duration_ms"] is None

    def test_ready_object_carries_format_duration_window_trimmed(self):
        obj = audio_object(
            seq=5,
            base_url="http://127.0.0.1:6923",
            state=ClipState.READY,
            fmt="opus",
            duration_ms=2140.0,
            window=WindowBounds(start_ms=-1800.0, end_ms=340.0),
            trimmed=True,
            captured_at_ms=1000.0,
        )
        assert obj["status"] == "ready"
        assert obj["url"] == "http://127.0.0.1:6923/clip/5"
        assert obj["format"] == "opus"
        assert obj["duration_ms"] == 2140.0
        # window is relative to captured_at
        assert obj["window"] == {"start_ms": -2800.0, "end_ms": -660.0}
        assert obj["trimmed"] is True
