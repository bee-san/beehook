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
    MAX_CLIP_RESPONSE_BYTES,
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


def _store(audio_dir: Path, **kwargs: object) -> ClipStore:
    return ClipStore(audio_dir=audio_dir, **kwargs)


class TestClipStorePendingReadyNone:
    def test_unknown_seq_is_404(self, tmp_path: Path):
        store = _store(tmp_path)
        result = store.serve(999)
        assert result.status == 404
        assert result.body is None

    def test_mark_pending_then_serve_is_202(self, tmp_path: Path):
        store = _store(tmp_path)
        store.mark_pending(5)
        result = store.serve(5)
        assert result.status == 202
        assert result.body is None

    def test_mark_ready_serves_200_with_body_and_content_type(self, tmp_path: Path):
        store = _store(tmp_path)
        store.mark_pending(5)
        store.mark_ready(_encoded(tmp_path, 5, "opus"), window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=True)
        result = store.serve(5)
        assert result.status == 200
        assert result.body == b"OggS-body"
        assert result.content_type == "audio/ogg"

    def test_wav_ready_has_wav_content_type(self, tmp_path: Path):
        store = _store(tmp_path)
        store.mark_ready(_encoded(tmp_path, 6, "wav"), window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=False)
        assert store.serve(6).content_type == "audio/wav"

    def test_mark_none_is_404(self, tmp_path: Path):
        store = _store(tmp_path)
        store.mark_pending(7)
        store.mark_none(7)
        assert store.serve(7).status == 404

    def test_evicted_ready_clip_becomes_404(self, tmp_path: Path):
        store = _store(tmp_path)
        clip = _encoded(tmp_path, 8, "opus")
        store.mark_ready(clip, window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=True)
        clip.path.unlink()  # retention sweep deleted it
        assert store.serve(8).status == 404

    def test_serve_rejects_a_non_integer_key(self, tmp_path: Path):
        store = _store(tmp_path)
        with pytest.raises(TypeError):
            store.serve("../etc/passwd")  # type: ignore[arg-type]

    def test_entries_are_evicted_at_the_configured_bound(self, tmp_path: Path):
        store = _store(tmp_path, max_entries=2)
        store.mark_pending(1)
        store.mark_pending(2)
        store.mark_pending(3)

        assert store.serve(1).status == 404
        assert store.serve(2).status == 202
        assert store.serve(3).status == 202
        assert len(store) == 2

    def test_updating_an_entry_does_not_defeat_the_bound(self, tmp_path: Path):
        store = _store(tmp_path, max_entries=2)
        store.mark_pending(1)
        store.mark_pending(2)
        store.mark_ready(
            _encoded(tmp_path, 1),
            window=WindowBounds(0.0, 100.0),
            duration_ms=90.0,
            trimmed=True,
        )
        store.mark_pending(3)

        assert store.serve(1).status == 404
        assert store.serve(2).status == 202
        assert store.serve(3).status == 202

    def test_oversized_clip_is_never_loaded_or_served(self, tmp_path: Path):
        store = _store(tmp_path, max_file_bytes=8)
        clip = _encoded(tmp_path, 10, "wav")
        clip.path.write_bytes(b"R" * 9)
        store.mark_ready(
            clip,
            window=WindowBounds(0.0, 100.0),
            duration_ms=90.0,
            trimmed=False,
        )

        result = store.serve(10)
        assert result.status == 404
        assert result.body is None

    def test_symlink_clip_is_not_served(self, tmp_path: Path):
        audio_dir = tmp_path / "audio"
        audio_dir.mkdir()
        external = tmp_path / "outside.wav"
        external.write_bytes(b"RIFF-outside")
        linked = audio_dir / "000011.wav"
        try:
            linked.symlink_to(external)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")
        store = _store(audio_dir)
        with pytest.raises(ValueError, match="audio"):
            store.mark_ready(
                EncodedClip(seq=11, path=linked, format="wav"),
                window=WindowBounds(0.0, 100.0),
                duration_ms=90.0,
                trimmed=False,
            )

        assert store.serve(11).status == 404
        assert external.read_bytes() == b"RIFF-outside"

    def test_regular_file_outside_explicit_audio_root_cannot_be_registered(
        self, tmp_path: Path
    ):
        audio_dir = tmp_path / "session" / "audio"
        audio_dir.mkdir(parents=True)
        external = tmp_path / "outside.wav"
        external.write_bytes(b"RIFF-secret-outside")
        store = _store(audio_dir)

        with pytest.raises(ValueError, match="audio"):
            store.mark_ready(
                EncodedClip(seq=12, path=external, format="wav"),
                window=WindowBounds(0.0, 100.0),
                duration_ms=90.0,
                trimmed=False,
            )

        assert store.serve(12).status == 404
        assert external.read_bytes() == b"RIFF-secret-outside"

    def test_serve_rejects_an_audio_root_reached_through_a_replaced_ancestor(
        self, tmp_path: Path
    ):
        session = tmp_path / "session"
        audio_dir = session / "audio"
        audio_dir.mkdir(parents=True)
        clip = _encoded(audio_dir, 13, "wav")
        store = _store(audio_dir)
        store.mark_ready(
            clip,
            window=WindowBounds(0.0, 100.0),
            duration_ms=90.0,
            trimmed=False,
        )

        moved = tmp_path / "original-session"
        session.rename(moved)
        external_session = tmp_path / "external-session"
        external_audio = external_session / "audio"
        external_audio.mkdir(parents=True)
        external = external_audio / clip.path.name
        external.write_bytes(b"RIFF-external")
        try:
            session.symlink_to(external_session, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"symlinks unavailable: {exc}")

        assert store.serve(13).status == 404
        assert external.read_bytes() == b"RIFF-external"
        assert (moved / "audio" / clip.path.name).read_bytes() == b"RIFF-body"

    def test_default_clip_ceiling_bounds_fallback_wav_memory(self):
        assert MAX_CLIP_RESPONSE_BYTES <= 8 * 1024 * 1024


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
