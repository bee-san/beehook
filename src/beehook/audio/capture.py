"""Helper-process supervisor and the ring feed (plan Part 7, D15).

``beehook-audio(.exe)`` is a separate process (not a Python C extension) so a
crash or hang in COM/WASAPI cannot take the host down — the host just sees EOF
and reports "audio unavailable" while text keeps flowing (D12). Its contract:

* stdout — raw interleaved s16le PCM, no header, no framing.
* stderr — NDJSON, one object per line; the FIRST is always
  ``{"event":"format","rate":R,"channels":C,"bits":16}``.
* stdin  — control channel; any close/EOF stops it (host kills after a grace).
* exit   — 0 clean, 2 bad args, 3 target gone, 4 unsupported OS, 5 activation
  failed, 6 stdout write failed.

The host waits at most ``FORMAT_TIMEOUT_MS`` for the format line, otherwise
declares audio unavailable. A crash/EOF respawns up to ``MAX_RESPAWNS`` times in
a 60 s window, each respawn bumping the ring epoch so no clip straddles a scene
change; past that, audio is disabled for the session. Every failure is additive:
audio is never load-bearing.

The supervisor is dependency-injected — ``spawn`` returns a process-like object
with ``stdout``/``stderr``/``poll``/``terminate``/``close_stdin`` — so the
handshake, ring feed, and every failure row are unit-testable without a real
subprocess or an audio device.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Callable, Protocol

from ..clock import Clock, MonotonicClock
from .ring import AudioFormat, RingBuffer

FORMAT_TIMEOUT_MS = 2000
MAX_RESPAWNS = 3
_RESPAWN_WINDOW_MS = 60_000
_READ_CHUNK_FRAMES = 4096

_HELPER_NAME = "beehook-audio.exe" if sys.platform == "win32" else "beehook-audio"

# Exit code -> AudioUnavailable reason (plan Part 7 exit table + failure modes).
_EXIT_REASON = {
    2: "bad_arguments",
    3: "target_exited",
    4: "unsupported_os",
    5: "activation_failed",
    6: "host_gone",
}


class AudioUnavailable(Exception):
    """Audio cannot be captured; the session continues with ``status: "none"``.

    ``reason`` is a stable machine code so ``doctor``/diagnostics can explain it
    without leaking a live HRESULT or path.
    """

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason


class HelperExit(Exception):
    """The helper exited; carries its numeric code for classification."""

    def __init__(self, code: int) -> None:
        super().__init__(f"helper exited with code {code}")
        self.code = code


class HelperProcess(Protocol):
    """The subset of a subprocess the supervisor drives."""

    stdout: object
    stderr: object

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def close_stdin(self) -> None: ...


def parse_format_line(line: bytes) -> AudioFormat:
    """Parse the helper's first stderr NDJSON object into an :class:`AudioFormat`."""
    try:
        obj = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"malformed helper format line: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("event") != "format":
        raise ValueError("first helper stderr line must be a format event")
    try:
        return AudioFormat(rate=int(obj["rate"]), channels=int(obj["channels"]), bits=int(obj["bits"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"invalid helper format fields: {exc}") from exc


def resolve_helper(*, search_dirs: tuple[Path, ...] = ()) -> str | None:
    """Return the helper binary path, or ``None`` when it is not installed.

    Looked for next to the package first, then on ``PATH`` — a missing helper
    disables audio for the session, it never fails text capture.
    """
    for directory in (*search_dirs, Path(__file__).resolve().parent.parent / "native"):
        candidate = directory / _HELPER_NAME
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which(_HELPER_NAME)
    return found


class HelperSupervisor:
    """Owns the helper lifecycle and the single writer into the ring."""

    def __init__(
        self,
        *,
        spawn: Callable[[], HelperProcess],
        clock: Clock | None = None,
        ring_seconds: int | None = None,
    ) -> None:
        self._spawn = spawn
        self._clock = clock or MonotonicClock()
        self._ring_seconds = ring_seconds
        self._proc: HelperProcess | None = None
        self._ring: RingBuffer | None = None
        self._fmt: AudioFormat | None = None
        self._respawns: list[float] = []

    @property
    def ring(self) -> RingBuffer:
        if self._ring is None:
            raise RuntimeError("supervisor not started")
        return self._ring

    @property
    def fmt(self) -> AudioFormat:
        if self._fmt is None:
            raise RuntimeError("supervisor not started")
        return self._fmt

    def start(self) -> AudioFormat:
        """Spawn the helper and read its declared format, or raise ``AudioUnavailable``."""
        proc = self._spawn()
        self._proc = proc
        fmt = self._read_format(proc)
        self._fmt = fmt
        if self._ring_seconds is not None:
            self._ring = RingBuffer(fmt, clock=self._clock, ring_seconds=self._ring_seconds)
        else:
            self._ring = RingBuffer(fmt, clock=self._clock)
        return fmt

    def _read_format(self, proc: HelperProcess) -> AudioFormat:
        line = proc.stderr.readline()  # type: ignore[attr-defined]
        if not line:
            code = proc.poll()
            if code is not None and code != 0:
                reason = _EXIT_REASON.get(code, "activation_failed")
                raise AudioUnavailable(reason, f"helper exited before format (code {code})")
            raise AudioUnavailable("no_format", "helper produced no format line")
        try:
            return parse_format_line(line.rstrip(b"\n"))
        except ValueError as exc:
            raise AudioUnavailable("no_format", str(exc)) from exc

    def pump_once(self) -> int:
        """Drain one available stdout chunk into the ring. Returns frames written."""
        if self._proc is None or self._ring is None:
            raise RuntimeError("supervisor not started")
        bpf = self._ring.fmt.bytes_per_frame
        want = _READ_CHUNK_FRAMES * bpf
        data = self._proc.stdout.read(want)  # type: ignore[attr-defined]
        if not data:
            return 0
        usable = len(data) - (len(data) % bpf)  # drop any partial trailing frame
        if usable <= 0:
            return 0
        self._ring.write(data[:usable])
        return usable // bpf

    def restart(self) -> None:
        """Respawn the helper on EOF/crash, bumping the epoch; disable if unstable."""
        now = self._clock.now_ms()
        self._respawns = [t for t in self._respawns if now - t < _RESPAWN_WINDOW_MS]
        if len(self._respawns) >= MAX_RESPAWNS:
            raise AudioUnavailable("helper_unstable", "helper restarted too many times; audio disabled")
        self._respawns.append(now)
        old = self._proc
        if old is not None:
            try:
                old.terminate()
            except Exception:  # noqa: BLE001 - teardown is best-effort
                pass
        if self._ring is not None:
            self._ring.restart()  # bump epoch + clear so no clip straddles the change
        self._proc = self._spawn()
        # Re-read the format; a restarted helper re-declares it.
        self._fmt = self._read_format(self._proc)

    def stop(self) -> None:
        """Signal the helper to stop (stdin EOF) and terminate after the grace."""
        proc, self._proc = self._proc, None
        if proc is None:
            return
        try:
            proc.close_stdin()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001
            pass
