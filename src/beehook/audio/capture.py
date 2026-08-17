"""Helper-process supervisor and the ring feed (plan Part 7, D15).

``beehook-audio(.exe)`` is a separate process (not a Python C extension) so a
crash or hang in COM/WASAPI cannot take the host down — the host just sees EOF
and reports "audio unavailable" while text keeps flowing (D12). Its contract:

* stdout — raw interleaved s16le PCM, no header, no framing.
* stderr — NDJSON, one object per line; the FIRST is a ``format`` object on
  success or a sanitized ``fatal`` object when startup cannot reach capture.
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
import threading
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Full, Queue
from typing import Callable, Protocol

from ..clock import Clock, MonotonicClock
from .ring import AudioFormat, RingBuffer

FORMAT_TIMEOUT_MS = 2000
PCM_READ_TIMEOUT_MS = 2000
MAX_FORMAT_LINE_BYTES = 4096
PROCESS_WAIT_SECONDS = 0.5
READER_JOIN_SECONDS = 1.0
MAX_RESPAWNS = 3
_RESPAWN_WINDOW_MS = 60_000
_READ_CHUNK_FRAMES = 4096
_PCM_QUEUE_MAX_CHUNKS = 4
_QUEUE_PUT_POLL_SECONDS = 0.05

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
    def wait(self, timeout: float | None = None) -> int: ...
    def kill(self) -> None: ...
    def close_stdin(self) -> None: ...


@dataclass(frozen=True, slots=True)
class _PcmRead:
    data: bytes | None = None
    error: Exception | None = None
    eof: bool = False


class _PcmReader:
    """One bounded stdout reader owned by one helper process lifecycle."""

    def __init__(self, proc: HelperProcess, chunk_bytes: int) -> None:
        self.chunk_bytes = chunk_bytes
        self.queue: Queue[_PcmRead] = Queue(maxsize=_PCM_QUEUE_MAX_CHUNKS)
        self._proc = proc
        self._stop = threading.Event()
        self._terminal: _PcmRead | None = None
        self.thread = threading.Thread(
            target=self._run,
            name="beehook-audio-pcm-reader",
            daemon=True,
        )

    def start(self) -> None:
        self.thread.start()

    def request_stop(self) -> None:
        self._stop.set()

    def join(self) -> None:
        self.thread.join(timeout=READER_JOIN_SECONDS)

    def get(self, timeout: float) -> _PcmRead:
        if self._terminal is not None:
            return self._terminal
        result = self.queue.get(timeout=timeout)
        if result.eof or result.error is not None:
            self._terminal = result
        return result

    def _publish(self, result: _PcmRead) -> bool:
        while not self._stop.is_set():
            try:
                self.queue.put(result, timeout=_QUEUE_PUT_POLL_SECONDS)
                return True
            except Full:
                continue
        return False

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                data = self._proc.stdout.read(self.chunk_bytes)  # type: ignore[attr-defined]
            except Exception as exc:  # noqa: BLE001 - pipe errors disable only audio
                self._publish(_PcmRead(error=exc))
                return
            if self._stop.is_set():
                return
            if not isinstance(data, bytes):
                self._publish(
                    _PcmRead(error=TypeError("helper PCM read did not return bytes"))
                )
                return
            if len(data) > self.chunk_bytes:
                self._publish(
                    _PcmRead(
                        error=ValueError(
                            "helper PCM read exceeded the requested bound"
                        )
                    )
                )
                return
            if not data:
                self._publish(_PcmRead(eof=True))
                return
            if not self._publish(_PcmRead(data=data)):
                return


def parse_format_line(line: bytes) -> AudioFormat:
    """Parse the helper's first stderr NDJSON object into an :class:`AudioFormat`."""
    try:
        obj = json.loads(line.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"malformed helper format line: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("event") != "format":
        raise ValueError("first helper stderr line must be a format event")
    try:
        return AudioFormat(
            rate=obj["rate"],
            channels=obj["channels"],
            bits=obj["bits"],
        )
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
        self._pcm_reader: _PcmReader | None = None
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
        self._retire_active(invalidate_ring=True)
        proc = self._spawn_process()
        self._proc = proc
        try:
            fmt = self._read_format(proc)
        except AudioUnavailable:
            self._proc = None
            self._ring = None
            self._fmt = None
            raise
        self._fmt = fmt
        try:
            self._ring = self._new_ring(fmt)
        except (MemoryError, OverflowError, ValueError) as exc:
            self._proc = None
            self._fmt = None
            self._terminate(proc)
            raise AudioUnavailable(
                "invalid_format",
                f"could not allocate bounded audio ring: {type(exc).__name__}",
            ) from exc
        try:
            self._start_pcm_reader(proc, fmt)
        except Exception as exc:  # noqa: BLE001 - thread startup disables only audio
            self._proc = None
            self._ring = None
            self._fmt = None
            self._terminate(proc)
            raise AudioUnavailable(
                "capture_read_failed",
                f"could not start helper PCM reader: {type(exc).__name__}",
            ) from exc
        return fmt

    def _read_format(self, proc: HelperProcess) -> AudioFormat:
        result: Queue[tuple[object | None, Exception | None]] = Queue(maxsize=1)

        def read_line() -> None:
            try:
                line = proc.stderr.readline(MAX_FORMAT_LINE_BYTES + 1)  # type: ignore[attr-defined]
                result.put((line, None))
            except Exception as exc:  # noqa: BLE001 - pipe errors disable only audio
                result.put((None, exc))

        reader = threading.Thread(
            target=read_line,
            name="beehook-audio-format-reader",
            daemon=True,
        )
        reader.start()
        try:
            try:
                line, error = result.get(timeout=FORMAT_TIMEOUT_MS / 1000.0)
            except Empty as exc:
                raise AudioUnavailable(
                    "format_timeout",
                    f"helper produced no format within {FORMAT_TIMEOUT_MS} ms",
                ) from exc
            if error is not None:
                raise AudioUnavailable(
                    "format_read_failed",
                    f"could not read helper format: {type(error).__name__}",
                ) from error
            if not isinstance(line, bytes):
                raise AudioUnavailable("no_format", "helper format line was not bytes")
            if len(line) > MAX_FORMAT_LINE_BYTES:
                raise AudioUnavailable(
                    "no_format",
                    "helper format line exceeded the size limit",
                )
            if not line:
                reason = self._exit_reason(proc)
                if reason is not None:
                    raise AudioUnavailable(
                        reason,
                        f"audio helper exited before format: {reason}",
                    )
                raise AudioUnavailable("no_format", "helper produced no format line")
            return self._parse_first_event(line.rstrip(b"\r\n"), proc)
        except AudioUnavailable:
            self._terminate(proc)
            raise
        finally:
            reader.join(timeout=READER_JOIN_SECONDS)

    @staticmethod
    def _parse_first_event(line: bytes, proc: HelperProcess) -> AudioFormat:
        try:
            obj = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise AudioUnavailable(
                "no_format",
                "helper first line was not valid NDJSON",
            ) from exc
        if not isinstance(obj, dict):
            raise AudioUnavailable("no_format", "helper first line was not an object")
        event = obj.get("event")
        if event == "format":
            try:
                return parse_format_line(line)
            except ValueError as exc:
                raise AudioUnavailable(
                    "no_format",
                    "helper format fields were invalid",
                ) from exc
        if event == "fatal":
            raw_reason = obj.get("reason")
            reason = _sanitize_fatal_reason(raw_reason)
            if reason is None:
                reason = HelperSupervisor._exit_reason(proc) or "activation_failed"
            raise AudioUnavailable(reason, f"audio helper reported {reason}")
        raise AudioUnavailable("no_format", "helper first line was not a format event")

    @staticmethod
    def _exit_reason(proc: HelperProcess) -> str | None:
        try:
            code = proc.poll()
        except Exception:
            return None
        if code is None or code == 0:
            return None
        return _EXIT_REASON.get(code, "activation_failed")

    def pump_once(self) -> int:
        """Drain one available stdout chunk into the ring. Returns frames written."""
        reader = self._pcm_reader
        ring = self._ring
        if self._proc is None or reader is None or ring is None:
            raise RuntimeError("supervisor not started")
        bpf = ring.fmt.bytes_per_frame
        try:
            result = reader.get(PCM_READ_TIMEOUT_MS / 1000.0)
        except Empty as exc:
            self._retire_active(invalidate_ring=True)
            raise AudioUnavailable(
                "capture_timeout",
                f"helper produced no PCM within {PCM_READ_TIMEOUT_MS} ms",
            ) from exc
        if reader is not self._pcm_reader or ring is not self._ring:
            raise AudioUnavailable(
                "capture_read_failed",
                "helper PCM lifecycle changed during read",
            )
        if result.error is not None:
            error = result.error
            self._retire_active(invalidate_ring=True)
            raise AudioUnavailable(
                "capture_read_failed",
                f"could not read helper PCM: {type(error).__name__}",
            ) from error
        if result.eof:
            return 0
        data = result.data
        if not isinstance(data, bytes):
            self._retire_active(invalidate_ring=True)
            raise AudioUnavailable(
                "capture_read_failed",
                "helper PCM reader returned an invalid result",
            )
        want = reader.chunk_bytes
        if len(data) > want:
            self._retire_active(invalidate_ring=True)
            raise AudioUnavailable(
                "capture_read_failed",
                "helper PCM read exceeded the requested bound",
            )
        if not data:
            return 0
        usable = len(data) - (len(data) % bpf)  # drop any partial trailing frame
        if usable <= 0:
            return 0
        try:
            ring.write(data[:usable])
        except Exception as exc:  # noqa: BLE001 - pipe errors disable only audio
            self._retire_active(invalidate_ring=True)
            raise AudioUnavailable(
                "capture_read_failed",
                f"could not write helper PCM: {type(exc).__name__}",
            ) from exc
        return usable // bpf

    def restart(self) -> None:
        """Respawn the helper on EOF/crash, bumping the epoch; disable if unstable."""
        now = self._clock.now_ms()
        self._respawns = [t for t in self._respawns if now - t < _RESPAWN_WINDOW_MS]
        if len(self._respawns) >= MAX_RESPAWNS:
            self._retire_active(invalidate_ring=True)
            raise AudioUnavailable("helper_unstable", "helper restarted too many times; audio disabled")
        self._respawns.append(now)
        old_ring = self._ring
        next_epoch = 0
        if old_ring is not None:
            old_ring.restart()  # invalidate every outstanding window immediately
            next_epoch = old_ring.epoch
        old_proc, self._proc = self._proc, None
        old_reader, self._pcm_reader = self._pcm_reader, None
        self._ring = None
        self._fmt = None
        self._retire(old_proc, old_reader)
        try:
            proc = self._spawn_process()
        except AudioUnavailable:
            raise
        self._proc = proc
        try:
            fmt = self._read_format(proc)
        except AudioUnavailable:
            self._proc = None
            self._ring = None
            self._fmt = None
            raise
        if old_ring is None or old_ring.fmt != fmt:
            try:
                ring = self._new_ring(fmt, initial_epoch=next_epoch)
            except (MemoryError, OverflowError, ValueError) as exc:
                self._proc = None
                self._terminate(proc)
                raise AudioUnavailable(
                    "invalid_format",
                    f"could not allocate bounded audio ring: {type(exc).__name__}",
                ) from exc
        else:
            ring = old_ring
        self._ring = ring
        self._fmt = fmt
        try:
            self._start_pcm_reader(proc, fmt)
        except Exception as exc:  # noqa: BLE001 - thread startup disables only audio
            self._proc = None
            self._ring = None
            self._fmt = None
            self._terminate(proc)
            raise AudioUnavailable(
                "capture_read_failed",
                f"could not start helper PCM reader: {type(exc).__name__}",
            ) from exc

    def _spawn_process(self) -> HelperProcess:
        try:
            return self._spawn()
        except Exception as exc:  # noqa: BLE001 - process startup cannot reach text
            raise AudioUnavailable(
                "spawn_failed",
                f"could not start audio helper: {type(exc).__name__}",
            ) from exc

    def _new_ring(self, fmt: AudioFormat, *, initial_epoch: int = 0) -> RingBuffer:
        kwargs = {"clock": self._clock, "initial_epoch": initial_epoch}
        if self._ring_seconds is not None:
            return RingBuffer(fmt, ring_seconds=self._ring_seconds, **kwargs)
        return RingBuffer(fmt, **kwargs)

    def _start_pcm_reader(self, proc: HelperProcess, fmt: AudioFormat) -> None:
        reader = _PcmReader(proc, _READ_CHUNK_FRAMES * fmt.bytes_per_frame)
        reader.start()
        self._pcm_reader = reader

    def _retire_active(self, *, invalidate_ring: bool) -> None:
        proc, self._proc = self._proc, None
        reader, self._pcm_reader = self._pcm_reader, None
        ring, self._ring = self._ring, None
        self._fmt = None
        if invalidate_ring and ring is not None:
            ring.restart()
        self._retire(proc, reader)

    @staticmethod
    def _retire(proc: HelperProcess | None, reader: _PcmReader | None) -> None:
        if reader is not None:
            reader.request_stop()
        if proc is not None:
            HelperSupervisor._terminate(proc)
        if reader is not None:
            reader.join()

    @staticmethod
    def _terminate(proc: HelperProcess) -> None:
        exited = False
        try:
            proc.terminate()
        except Exception:  # noqa: BLE001 - teardown is best-effort
            pass
        try:
            proc.wait(timeout=PROCESS_WAIT_SECONDS)
            exited = True
        except Exception:  # noqa: BLE001 - timeout/broken process both escalate
            pass
        if not exited:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001 - teardown remains best-effort
                pass
            try:
                proc.wait(timeout=PROCESS_WAIT_SECONDS)
            except Exception:  # noqa: BLE001 - no further escalation is available
                pass
        try:
            proc.close_stdin()
        except Exception:  # noqa: BLE001 - teardown remains best-effort
            pass
        for stream_name in ("stdout", "stderr"):
            try:
                close = getattr(getattr(proc, stream_name), "close")
                close()
            except Exception:  # noqa: BLE001 - teardown remains best-effort
                pass

    def stop(self) -> None:
        """Signal the helper to stop (stdin EOF) and terminate after the grace."""
        proc = self._proc
        if proc is None:
            self._retire_active(invalidate_ring=True)
            return
        try:
            proc.close_stdin()
        except Exception:  # noqa: BLE001
            pass
        self._retire_active(invalidate_ring=True)


def _sanitize_fatal_reason(reason: object) -> str | None:
    if not isinstance(reason, str):
        return None
    stable = {
        "bad_arguments",
        "target_exited",
        "unsupported_os",
        "activation_failed",
        "host_gone",
    }
    if reason in stable:
        return reason
    bad_argument_reasons = {
        "missing_value",
        "bad_number",
        "unsupported_no_tree",
        "unsupported_include_render",
        "unknown_flag",
        "missing_pid",
        "bad_format",
        "unsupported_rate",
        "too_many_channels",
    }
    return "bad_arguments" if reason in bad_argument_reasons else None
