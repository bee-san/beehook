"""Clip encoding + retention (plan Part 7, D15).

Opus in an Ogg container (``.opus``) when ``ffmpeg`` is on PATH — smallest at
speech bitrates and accepted by Anki/AnkiConnect and every browser. Without
``ffmpeg``, a RIFF WAV via the stdlib ``wave`` module: zero dependencies, always
available, and a missing encoder must never cost the line its audio.

On-disk layout (the session id partitions the tree; the wire route is ``seq``
alone)::

    <local-appdata>/beehook/sessions/<session-id>/audio/<seq:06d>.opus

Retention is a fixed sweep — the most recent ``RETAIN_CLIPS`` clips or
``RETAIN_BYTES``, whichever binds first, evicting by ascending sequence — plus a
startup sweep of session directories older than ``RETAIN_DAYS``.

The five audio *settings* are timing knobs in ``trim.py``; the constants below
are properties of the encoder and the disk and belong in code (plan Part 7).
"""

from __future__ import annotations

import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .ring import AudioFormat

OPUS_BITRATE = 32_000
RETAIN_CLIPS = 500
RETAIN_BYTES = 500 * 1024 * 1024
RETAIN_DAYS = 7

Runner = Callable[[list[str]], int]


@dataclass(frozen=True, slots=True)
class EncodedClip:
    """The finished clip on disk."""

    seq: int
    path: Path
    format: str  # "opus" | "wav"


def _default_runner(argv: list[str]) -> int:
    try:
        completed = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return 127
    return completed.returncode


class ClipEncoder:
    """Encode trimmed PCM to the session's audio directory.

    ``ffmpeg`` is the resolved binary name/path or ``None`` when unavailable;
    when ``None`` (or when the ffmpeg run fails) the WAV fallback is used.
    """

    def __init__(
        self,
        *,
        session_dir: Path | str,
        ffmpeg: str | None,
        runner: Runner | None = None,
    ) -> None:
        self._audio_dir = Path(session_dir) / "audio"
        self._ffmpeg = ffmpeg
        self._runner = runner or _default_runner

    @property
    def audio_dir(self) -> Path:
        return self._audio_dir

    def encode(self, *, seq: int, pcm: bytes, fmt: AudioFormat) -> EncodedClip | None:
        """Encode a clip, or return ``None`` when the disk write fails.

        A full disk (``ENOSPC``) or any other write ``OSError`` must degrade the
        line's audio to ``status: "none"`` — it can never raise onto the commit
        path or leave a partial file for the retention sweep to trip over.
        """
        if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
            raise ValueError("seq must be a non-negative integer")
        try:
            self._audio_dir.mkdir(parents=True, exist_ok=True)
            if self._ffmpeg is not None:
                clip = self._encode_opus(seq, pcm, fmt)
                if clip is not None:
                    return clip
            return self._encode_wav(seq, pcm, fmt)
        except OSError:
            # Disk full / permission / I/O error: audio is never load-bearing,
            # so drop it for this line and make sure no partial artifact remains.
            for suffix in (".opus", ".wav", ".s16le"):
                (self._audio_dir / f"{seq:06d}{suffix}").unlink(missing_ok=True)
            return None

    def _encode_opus(self, seq: int, pcm: bytes, fmt: AudioFormat) -> EncodedClip | None:
        out = self._audio_dir / f"{seq:06d}.opus"
        argv = [
            self._ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-y",
            "-f",
            "s16le",
            "-ar",
            str(fmt.rate),
            "-ac",
            str(fmt.channels),
            "-i",
            "pipe:0",
            "-c:a",
            "libopus",
            "-b:a",
            str(OPUS_BITRATE),
            str(out),
        ]
        # The trimmed PCM is small; hand it via a temporary raw file so the
        # injected runner stays a simple argv->int contract.
        raw = self._audio_dir / f"{seq:06d}.s16le"
        raw.write_bytes(pcm)
        argv[argv.index("pipe:0")] = str(raw)
        try:
            code = self._runner(argv)
        finally:
            raw.unlink(missing_ok=True)
        if code == 0 and out.exists():
            return EncodedClip(seq=seq, path=out, format="opus")
        out.unlink(missing_ok=True)
        return None

    def _encode_wav(self, seq: int, pcm: bytes, fmt: AudioFormat) -> EncodedClip:
        out = self._audio_dir / f"{seq:06d}.wav"
        with wave.open(str(out), "wb") as handle:
            handle.setnchannels(fmt.channels)
            handle.setsampwidth(fmt.bits // 8)
            handle.setframerate(fmt.rate)
            handle.writeframes(pcm)
        return EncodedClip(seq=seq, path=out, format="wav")


def _seq_of(path: Path) -> int:
    try:
        return int(path.stem)
    except ValueError:
        return -1


def sweep_retention(audio_dir: Path | str, *, max_clips: int, max_bytes: int) -> int:
    """Evict clips by ascending sequence until under both caps. Returns count removed."""
    directory = Path(audio_dir)
    if not directory.is_dir():
        return 0
    clips = sorted(
        (p for p in directory.iterdir() if p.is_file() and _seq_of(p) >= 0),
        key=_seq_of,
    )
    sizes = [p.stat().st_size for p in clips]
    total = sum(sizes)
    removed = 0
    index = 0
    while clips and (len(clips) - index > max_clips or total > max_bytes):
        victim = clips[index]
        total -= sizes[index]
        victim.unlink(missing_ok=True)
        removed += 1
        index += 1
    return removed


def sweep_old_sessions(sessions_dir: Path | str, *, keep_days: int) -> int:
    """Delete session directories whose mtime is older than ``keep_days``. Count removed."""
    directory = Path(sessions_dir)
    if not directory.is_dir():
        return 0
    cutoff = time.time() - keep_days * 86_400
    removed = 0
    for child in directory.iterdir():
        if not child.is_dir():
            continue
        try:
            mtime = child.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            _rmtree(child)
            removed += 1
    return removed


def _rmtree(path: Path) -> None:
    for child in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        try:
            child.unlink() if child.is_file() or child.is_symlink() else child.rmdir()
        except OSError:
            pass
    try:
        path.rmdir()
    except OSError:
        pass
