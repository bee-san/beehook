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

import os
import shutil
import stat
import subprocess
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ._filesystem import (
    direct_child,
    ensure_safe_directory,
    is_reparse,
    is_safe_directory,
    lexical_absolute,
    open_bounded_regular,
    open_new_regular,
    open_safe_directory_fd,
    safe_unlink_child,
)
from .ring import AudioFormat

OPUS_BITRATE = 32_000
RETAIN_CLIPS = 500
RETAIN_BYTES = 500 * 1024 * 1024
RETAIN_DAYS = 7
FFMPEG_TIMEOUT_SECONDS = 30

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
            timeout=FFMPEG_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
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
        absolute_session = lexical_absolute(session_dir)
        self._session_dir = absolute_session
        self._audio_dir = (
            absolute_session / "audio"
            if absolute_session is not None
            else Path(session_dir) / "audio"
        )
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
            if self._session_dir is None:
                return None
            if ensure_safe_directory(self._session_dir) is None:
                return None
            if ensure_safe_directory(self._audio_dir) is None:
                return None
            if self._ffmpeg is not None:
                clip = self._encode_opus(seq, pcm, fmt)
                if clip is not None:
                    return clip
            return self._encode_wav(seq, pcm, fmt)
        except Exception:  # noqa: BLE001 - every codec/disk failure is audio-only
            self._cleanup(seq)
            return None

    def _encode_opus(self, seq: int, pcm: bytes, fmt: AudioFormat) -> EncodedClip | None:
        out = self._audio_dir / f"{seq:06d}.opus"
        try:
            out.lstat()
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return None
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
        raw_handle = open_new_regular(self._audio_dir, raw.name)
        if raw_handle is None:
            return None
        with raw_handle:
            raw_handle.write(pcm)
        argv[argv.index("pipe:0")] = str(raw)
        try:
            code = self._runner(argv)
        finally:
            safe_unlink_child(self._audio_dir, raw.name)
        if code == 0 and is_safe_directory(self._audio_dir):
            opened = open_bounded_regular(self._audio_dir, out.name, RETAIN_BYTES)
            if opened is not None:
                handle, _ = opened
                handle.close()
                return EncodedClip(seq=seq, path=out, format="opus")
        safe_unlink_child(self._audio_dir, out.name)
        return None

    def _encode_wav(self, seq: int, pcm: bytes, fmt: AudioFormat) -> EncodedClip:
        out = self._audio_dir / f"{seq:06d}.wav"
        raw_handle = open_new_regular(self._audio_dir, out.name)
        if raw_handle is None:
            raise OSError("audio output path is not a safe new regular file")
        with raw_handle:
            with wave.open(raw_handle, "wb") as handle:
                handle.setnchannels(fmt.channels)
                handle.setsampwidth(fmt.bits // 8)
                handle.setframerate(fmt.rate)
                handle.writeframes(pcm)
        return EncodedClip(seq=seq, path=out, format="wav")

    def _cleanup(self, seq: int) -> None:
        if self._session_dir is None or not is_safe_directory(self._audio_dir):
            return
        for suffix in (".opus", ".wav", ".s16le"):
            safe_unlink_child(self._audio_dir, f"{seq:06d}{suffix}")


def _seq_of(path: Path) -> int:
    try:
        return int(path.stem)
    except ValueError:
        return -1


def sweep_retention(audio_dir: Path | str, *, max_clips: int, max_bytes: int) -> int:
    """Evict clips by ascending sequence until under both caps. Returns count removed."""
    if (
        isinstance(max_clips, bool)
        or not isinstance(max_clips, int)
        or max_clips < 0
        or isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or max_bytes < 0
    ):
        raise ValueError("retention caps must be non-negative integers")
    directory = lexical_absolute(audio_dir)
    if directory is None or not is_safe_directory(directory):
        return 0
    candidates: list[tuple[Path, int]] = []
    try:
        children = tuple(directory.iterdir())
    except OSError:
        return 0
    for path in children:
        try:
            info = path.lstat()
        except OSError:
            continue
        if is_reparse(info) or not stat.S_ISREG(info.st_mode) or _seq_of(path) < 0:
            continue
        candidates.append((path, info.st_size))
    candidates.sort(key=lambda item: _seq_of(item[0]))
    clips = [item[0] for item in candidates]
    sizes = [item[1] for item in candidates]
    total = sum(sizes)
    remaining = len(clips)
    removed = 0
    for victim, size in zip(clips, sizes, strict=True):
        if remaining <= max_clips and total <= max_bytes:
            break
        if (
            direct_child(directory, victim) is not None
            and safe_unlink_child(directory, victim.name)
        ):
            total -= size
            remaining -= 1
            removed += 1
    return removed


def sweep_old_sessions(sessions_dir: Path | str, *, keep_days: int) -> int:
    """Delete session directories whose mtime is older than ``keep_days``. Count removed."""
    if isinstance(keep_days, bool) or not isinstance(keep_days, int) or keep_days < 0:
        raise ValueError("keep_days must be a non-negative integer")
    directory = lexical_absolute(sessions_dir)
    if directory is None or not is_safe_directory(directory):
        return 0
    cutoff = time.time() - keep_days * 86_400
    removed = 0
    try:
        children = tuple(directory.iterdir())
    except OSError:
        return 0
    for child in children:
        try:
            info = child.lstat()
        except OSError:
            continue
        if is_reparse(info) or not stat.S_ISDIR(info.st_mode):
            continue
        if info.st_mtime < cutoff and _rmtree(child):
            removed += 1
    return removed

def _rmtree(path: Path) -> bool:
    if not getattr(shutil.rmtree, "avoids_symlink_attacks", False):
        return False
    parent = path.parent
    if (
        direct_child(parent, path) is None
        or not is_safe_directory(parent)
        or not is_safe_directory(path)
    ):
        return False
    parent_descriptor = open_safe_directory_fd(parent)
    try:
        if parent_descriptor is not None:
            shutil.rmtree(path.name, dir_fd=parent_descriptor)
        elif os.name == "nt":
            # Windows' safe rmtree implementation has no dir-fd API. Recheck
            # every reparse component immediately before invoking it.
            if not is_safe_directory(path):
                return False
            shutil.rmtree(path)
        else:
            return False
    except (OSError, TypeError):
        return False
    finally:
        if parent_descriptor is not None:
            os.close(parent_descriptor)
    return not os.path.lexists(path)
