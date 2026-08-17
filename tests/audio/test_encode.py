"""Encoder + retention unit tests (plan Part 7, 10.2 audio row).

ffmpeg is invoked through an injected runner so the Opus path is testable
without the binary; the WAV fallback uses the stdlib ``wave`` module and always
produces a valid RIFF file. Retention sweeps evict by ascending sequence and by
age, deterministically.
"""

from __future__ import annotations

import struct
import wave
from pathlib import Path

import pytest

from beehook.audio.encode import (
    OPUS_BITRATE,
    RETAIN_BYTES,
    RETAIN_CLIPS,
    RETAIN_DAYS,
    ClipEncoder,
    EncodedClip,
    sweep_retention,
)
from beehook.audio.ring import AudioFormat


def _fmt() -> AudioFormat:
    return AudioFormat(rate=48_000, channels=2, bits=16)


def _pcm(frames: int, channels: int = 2) -> bytes:
    return struct.pack("<" + "h" * (frames * channels), *([1234] * (frames * channels)))


class TestConstants:
    def test_retention_and_bitrate_match_the_plan(self):
        assert OPUS_BITRATE == 32_000
        assert RETAIN_CLIPS == 500
        assert RETAIN_BYTES == 500 * 1024 * 1024
        assert RETAIN_DAYS == 7


class TestWavFallback:
    def test_writes_valid_wav_when_no_ffmpeg(self, tmp_path: Path):
        encoder = ClipEncoder(session_dir=tmp_path, ffmpeg=None)
        clip = encoder.encode(seq=7, pcm=_pcm(4_800), fmt=_fmt())
        assert isinstance(clip, EncodedClip)
        assert clip.format == "wav"
        assert clip.path.exists()
        assert clip.path.suffix == ".wav"
        with wave.open(str(clip.path), "rb") as handle:
            assert handle.getnchannels() == 2
            assert handle.getframerate() == 48_000
            assert handle.getsampwidth() == 2
            assert handle.getnframes() == 4_800

    def test_seq_names_the_file_zero_padded(self, tmp_path: Path):
        encoder = ClipEncoder(session_dir=tmp_path, ffmpeg=None)
        clip = encoder.encode(seq=42, pcm=_pcm(48), fmt=_fmt())
        assert clip.path.name == "000042.wav"


class TestOpusPath:
    def test_uses_ffmpeg_when_available(self, tmp_path: Path):
        calls: list[list[str]] = []

        def runner(argv: list[str]) -> int:
            calls.append(argv)
            Path(argv[-1]).write_bytes(b"OggS-fake-opus")  # ffmpeg writes the output
            return 0

        encoder = ClipEncoder(session_dir=tmp_path, ffmpeg="ffmpeg", runner=runner)
        clip = encoder.encode(seq=1, pcm=_pcm(4_800), fmt=_fmt())
        assert clip.format == "opus"
        assert clip.path.suffix == ".opus"
        assert clip.path.read_bytes() == b"OggS-fake-opus"
        argv = calls[0]
        assert "ffmpeg" == argv[0]
        assert "libopus" in argv
        assert str(OPUS_BITRATE) in argv

    def test_falls_back_to_wav_when_ffmpeg_fails(self, tmp_path: Path):
        def runner(argv: list[str]) -> int:
            return 1  # ffmpeg failed

        encoder = ClipEncoder(session_dir=tmp_path, ffmpeg="ffmpeg", runner=runner)
        clip = encoder.encode(seq=3, pcm=_pcm(48), fmt=_fmt())
        assert clip.format == "wav"
        assert clip.path.exists()


class TestDiskFull:
    """A full disk (ENOSPC) must degrade audio to ``none`` for the line, never
    raise onto the commit path and never leave a partial clip behind (plan Part
    7 failure table; acceptance: audio failure never suppresses/mutates text)."""

    def test_wav_write_out_of_space_returns_none_and_leaves_no_file(self, tmp_path, monkeypatch):
        encoder = ClipEncoder(session_dir=tmp_path, ffmpeg=None)

        real_open = wave.open

        def full_disk_open(*args, **kwargs):
            raise OSError(28, "No space left on device")  # errno.ENOSPC

        monkeypatch.setattr("beehook.audio.encode.wave.open", full_disk_open)

        clip = encoder.encode(seq=9, pcm=_pcm(48), fmt=_fmt())
        assert clip is None
        # No partial .wav left behind for the retention sweep or the clip store.
        assert list((tmp_path / "audio").glob("*.wav")) == []

    def test_opus_raw_write_out_of_space_returns_none_and_cleans_up(self, tmp_path, monkeypatch):
        # ffmpeg is "available" but the raw PCM spill fails with ENOSPC before
        # the runner is ever reached; nothing must be left on disk.
        def runner(argv):  # pragma: no cover - must not run when the spill fails
            raise AssertionError("runner reached despite ENOSPC on the raw spill")

        encoder = ClipEncoder(session_dir=tmp_path, ffmpeg="ffmpeg", runner=runner)

        original_write_bytes = Path.write_bytes

        def full_disk_write_bytes(self, data):
            if self.suffix == ".s16le":
                raise OSError(28, "No space left on device")
            return original_write_bytes(self, data)

        monkeypatch.setattr(Path, "write_bytes", full_disk_write_bytes)

        clip = encoder.encode(seq=11, pcm=_pcm(48), fmt=_fmt())
        assert clip is None
        audio_dir = tmp_path / "audio"
        assert list(audio_dir.glob("*.s16le")) == []
        assert list(audio_dir.glob("*.opus")) == []
        assert list(audio_dir.glob("*.wav")) == []


class TestRetentionSweep:
    def _make_clips(self, audio_dir: Path, count: int, size: int = 16) -> None:
        audio_dir.mkdir(parents=True, exist_ok=True)
        for seq in range(count):
            (audio_dir / f"{seq:06d}.opus").write_bytes(b"\x00" * size)

    def test_keeps_only_the_most_recent_by_count(self, tmp_path: Path):
        audio_dir = tmp_path / "audio"
        self._make_clips(audio_dir, 10)
        removed = sweep_retention(audio_dir, max_clips=4, max_bytes=RETAIN_BYTES)
        remaining = sorted(p.name for p in audio_dir.glob("*.opus"))
        assert remaining == ["000006.opus", "000007.opus", "000008.opus", "000009.opus"]
        assert removed == 6

    def test_evicts_by_ascending_sequence_under_byte_cap(self, tmp_path: Path):
        audio_dir = tmp_path / "audio"
        self._make_clips(audio_dir, 10, size=100)
        # Cap at 350 bytes -> only 3 newest 100-byte clips survive.
        sweep_retention(audio_dir, max_clips=RETAIN_CLIPS, max_bytes=350)
        remaining = sorted(p.name for p in audio_dir.glob("*.opus"))
        assert remaining == ["000007.opus", "000008.opus", "000009.opus"]

    def test_nothing_removed_when_under_both_caps(self, tmp_path: Path):
        audio_dir = tmp_path / "audio"
        self._make_clips(audio_dir, 3)
        assert sweep_retention(audio_dir, max_clips=500, max_bytes=RETAIN_BYTES) == 0


class TestSessionDirRetention:
    def test_deletes_session_dirs_older_than_retain_days(self, tmp_path: Path):
        import os
        import time

        sessions = tmp_path / "sessions"
        old = sessions / "20200101_000000_1234"
        new = sessions / "20990101_000000_5678"
        for directory in (old, new):
            (directory / "audio").mkdir(parents=True)
        old_time = time.time() - (RETAIN_DAYS + 1) * 86_400
        os.utime(old, (old_time, old_time))

        from beehook.audio.encode import sweep_old_sessions

        removed = sweep_old_sessions(sessions, keep_days=RETAIN_DAYS)
        assert not old.exists()
        assert new.exists()
        assert removed == 1
