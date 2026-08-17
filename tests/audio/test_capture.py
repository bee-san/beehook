"""Helper-supervisor unit tests (plan Part 7 helper spec + failure modes).

The supervisor is exercised with an in-memory fake process (stdout/stderr as
byte streams, a controllable exit code), so the format handshake, the ring feed,
epoch bumps on restart, and every failure row are deterministic without a real
subprocess or an audio device.
"""

from __future__ import annotations

import io
import subprocess
import struct
import threading
import time

import pytest

import beehook.audio.capture as capture_module
from beehook.audio.capture import (
    MAX_RESPAWNS,
    AudioUnavailable,
    HelperSupervisor,
    parse_format_line,
)
from beehook.audio.ring import AudioFormat
from beehook.clock import FakeClock


def _pcm(frames: int, channels: int, value: int = 3) -> bytes:
    return struct.pack("<" + "h" * (frames * channels), *([value] * (frames * channels)))


class _FakeProc:
    """A stand-in for the helper: canned stderr header + stdout PCM + exit code."""

    def __init__(
        self,
        *,
        stderr: bytes,
        stdout: bytes,
        returncode: int | None = 0,
        hang_on_wait: bool = False,
    ):
        self.events: list[str] = []
        self.stdout = _TrackedBytesIO(stdout, "stdout", self.events)
        self.stderr = _TrackedBytesIO(stderr, "stderr", self.events)
        self._returncode = returncode
        self._hang_on_wait = hang_on_wait
        self.terminated = False
        self.killed = False
        self.stdin_closed = False

    def poll(self):
        return self._returncode

    def terminate(self):
        self.events.append("terminate")
        self.terminated = True

    def wait(self, timeout=None):
        self.events.append("wait")
        if self._hang_on_wait and not self.killed:
            raise subprocess.TimeoutExpired("beehook-audio", timeout)
        return self._returncode if self._returncode is not None else 0

    def kill(self):
        self.events.append("kill")
        self.killed = True

    def close_stdin(self):
        self.events.append("close_stdin")
        self.stdin_closed = True


class _TrackedBytesIO(io.BytesIO):
    def __init__(self, data: bytes, name: str, events: list[str]):
        super().__init__(data)
        self._name = name
        self._events = events
        self.readers: list[threading.Thread] = []

    def read(self, size=-1):
        self.readers.append(threading.current_thread())
        return super().read(size)

    def close(self):
        if not self.closed:
            self._events.append(f"close_{self._name}")
        super().close()


class _BlockingStderr:
    def __init__(self, events: list[str] | None = None):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.reader: threading.Thread | None = None
        self.closed = False
        self._events = events

    def readline(self, _size=-1):
        self.reader = threading.current_thread()
        self.entered.set()
        self.release.wait()
        return b""

    def close(self):
        self.closed = True
        if self._events is not None:
            self._events.append("close_stderr")
        self.release.set()


class _BrokenStderr:
    def readline(self, _size=-1):
        raise OSError("pipe read failed")


class _BrokenStdout:
    def __init__(self):
        self.closed = False

    def read(self, _size):
        raise OSError("PCM pipe read failed")

    def close(self):
        self.closed = True


class _OversizedStdout:
    def __init__(self):
        self.requested = 0
        self.closed = False

    def read(self, size):
        self.requested = size
        return b"x" * (size + 1)

    def close(self):
        self.closed = True


class _BlockingStdout:
    def __init__(self, events: list[str]):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.reader: threading.Thread | None = None
        self.closed = False
        self._events = events

    def read(self, _size):
        self.reader = threading.current_thread()
        self.entered.set()
        self.release.wait()
        return b""

    def close(self):
        if not self.closed:
            self._events.append("close_stdout")
        self.closed = True
        self.release.set()


class _ChunkThenBlockStdout(_BlockingStdout):
    def __init__(self, chunk: bytes, events: list[str]):
        super().__init__(events)
        self._chunk = chunk
        self.chunk_read = threading.Event()

    def read(self, _size):
        self.reader = threading.current_thread()
        if self._chunk:
            chunk, self._chunk = self._chunk, b""
            self.chunk_read.set()
            return chunk
        self.entered.set()
        self.release.wait()
        return b""


class _EndlessStdout:
    def __init__(self):
        self.closed = False
        self.read_count = 0
        self.readers: list[threading.Thread] = []
        self.lock = threading.Lock()

    def read(self, size):
        with self.lock:
            self.read_count += 1
            self.readers.append(threading.current_thread())
            closed = self.closed
        return b"" if closed else bytes(size)

    def close(self):
        with self.lock:
            self.closed = True


def _pcm_reader(supervisor: HelperSupervisor):
    reader = supervisor._pcm_reader
    assert reader is not None
    return reader


class TestParseFormatLine:
    def test_parses_the_first_stderr_object(self):
        fmt = parse_format_line(b'{"event":"format","rate":44100,"channels":2,"bits":16}')
        assert fmt == AudioFormat(rate=44_100, channels=2, bits=16)

    def test_rejects_a_non_format_event(self):
        with pytest.raises(ValueError):
            parse_format_line(b'{"event":"log","msg":"hi"}')

    def test_rejects_malformed_json(self):
        with pytest.raises(ValueError):
            parse_format_line(b"not json")

    @pytest.mark.parametrize(
        "line",
        [
            b'{"event":"format","rate":48000.5,"channels":2,"bits":16}',
            b'{"event":"format","rate":"48000","channels":2,"bits":16}',
            b'{"event":"format","rate":48000,"channels":true,"bits":16}',
        ],
    )
    def test_rejects_coercible_or_non_integer_fields(self, line: bytes):
        with pytest.raises(ValueError):
            parse_format_line(line)


class TestFormatHandshake:
    def test_reads_declared_format_then_feeds_ring(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=_pcm(48_000, 2),
        )
        clock = FakeClock()
        sup = HelperSupervisor(spawn=lambda: proc, clock=clock)
        fmt = sup.start()
        assert fmt == AudioFormat(rate=48_000, channels=2, bits=16)
        while sup.pump_once():  # drain all available stdout into the ring
            pass
        assert sup.ring.frames_written == 48_000

    def test_repeated_pumps_use_one_lifecycle_owned_reader(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=_pcm(capture_module._READ_CHUNK_FRAMES * 3, 2),
        )
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()
        reader = _pcm_reader(sup)

        assert [sup.pump_once() for _ in range(3)] == [
            capture_module._READ_CHUNK_FRAMES
        ] * 3
        assert sup.pump_once() == 0
        assert proc.stdout.readers
        assert set(proc.stdout.readers) == {reader.thread}
        assert reader.thread is not threading.current_thread()

        sup.stop()
        assert not reader.thread.is_alive()
        assert not any(
            thread.name == "beehook-audio-pcm-reader" and thread.is_alive()
            for thread in threading.enumerate()
        )

    def test_pcm_prefetch_queue_has_a_finite_chunk_and_byte_bound(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
        )
        stdout = _EndlessStdout()
        proc.stdout = stdout
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()
        reader = _pcm_reader(sup)
        deadline = time.monotonic() + 1.0
        while stdout.read_count < reader.queue.maxsize + 1 and time.monotonic() < deadline:
            time.sleep(0.005)

        first_count = stdout.read_count
        time.sleep(0.05)
        second_count = stdout.read_count
        assert 0 < reader.queue.maxsize <= 16
        assert reader.queue.maxsize * reader.chunk_bytes <= 1024 * 1024
        assert first_count == second_count == reader.queue.maxsize + 1

        sup.stop()
        assert not reader.thread.is_alive()

    def test_stalled_pcm_pipe_times_out_and_retires_the_helper(self, monkeypatch):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
            returncode=None,
            hang_on_wait=True,
        )
        stdout = _BlockingStdout(proc.events)
        proc.stdout = stdout
        monkeypatch.setattr(capture_module, "PCM_READ_TIMEOUT_MS", 25, raising=False)
        monkeypatch.setattr(capture_module, "PROCESS_WAIT_SECONDS", 0.01)
        monkeypatch.setattr(capture_module, "READER_JOIN_SECONDS", 0.2)
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()
        reader = getattr(sup, "_pcm_reader", None)
        result: list[int | BaseException] = []
        finished = threading.Event()

        def pump() -> None:
            try:
                result.append(sup.pump_once())
            except BaseException as exc:  # captured for the assertion thread
                result.append(exc)
            finally:
                finished.set()

        worker = threading.Thread(target=pump, daemon=True)
        worker.start()
        try:
            assert stdout.entered.wait(1.0)
            assert finished.wait(0.5), "PCM read ignored PCM_READ_TIMEOUT_MS"
        finally:
            stdout.release.set()
            worker.join(timeout=1.0)

        assert reader is not None
        assert len(result) == 1
        assert isinstance(result[0], AudioUnavailable)
        assert result[0].reason == "capture_timeout"
        assert proc.terminated is True
        assert proc.killed is True
        assert proc.stdout.closed is True
        assert proc.stderr.closed is True
        assert not reader.thread.is_alive()
        assert sup._proc is None
        assert sup._pcm_reader is None
        with pytest.raises(RuntimeError, match="not started"):
            _ = sup.ring
        lifecycle = [event for event in proc.events if event in {"terminate", "wait", "kill"}]
        assert lifecycle == ["terminate", "wait", "kill", "wait"]
        close_stdout = max(
            index
            for index, event in enumerate(proc.events)
            if event == "close_stdout"
        )
        assert close_stdout > proc.events.index("kill")

    def test_pcm_eof_returns_zero_and_reader_exits(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
        )
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()
        reader = _pcm_reader(sup)

        assert sup.pump_once() == 0
        reader.thread.join(timeout=1.0)
        assert not reader.thread.is_alive()
        assert sup.pump_once() == 0
        sup.stop()

    def test_missing_format_line_within_timeout_declares_unavailable(self):
        # Helper that never emits a format line (empty stderr, exits 5).
        proc = _FakeProc(stderr=b"", stdout=b"", returncode=5)
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        with pytest.raises(AudioUnavailable):
            sup.start()

    def test_stalled_format_pipe_times_out_without_hanging(self, monkeypatch):
        proc = _FakeProc(stderr=b"", stdout=b"", returncode=None, hang_on_wait=True)
        stderr = _BlockingStderr(proc.events)
        proc.stderr = stderr
        monkeypatch.setattr(capture_module, "FORMAT_TIMEOUT_MS", 25)
        result: list[BaseException] = []
        finished = threading.Event()

        def start() -> None:
            try:
                HelperSupervisor(spawn=lambda: proc, clock=FakeClock()).start()
            except BaseException as exc:  # captured for the assertion thread
                result.append(exc)
            finally:
                finished.set()

        worker = threading.Thread(target=start, daemon=True)
        worker.start()
        assert stderr.entered.wait(1.0)
        try:
            assert finished.wait(0.5), "format handshake ignored FORMAT_TIMEOUT_MS"
        finally:
            stderr.release.set()
            worker.join(timeout=1.0)

        assert len(result) == 1
        assert isinstance(result[0], AudioUnavailable)
        assert result[0].reason == "format_timeout"
        assert proc.terminated is True
        assert proc.killed is True
        assert stderr.closed is True
        assert stderr.reader is not None
        assert not stderr.reader.is_alive()
        lifecycle = [event for event in proc.events if event in {"terminate", "wait", "kill"}]
        assert lifecycle == ["terminate", "wait", "kill", "wait"]

    def test_spawn_failure_is_contained_as_audio_unavailable(self):
        def fail_spawn():
            raise OSError("executable missing")

        with pytest.raises(AudioUnavailable) as excinfo:
            HelperSupervisor(spawn=fail_spawn, clock=FakeClock()).start()
        assert excinfo.value.reason == "spawn_failed"

    def test_format_pipe_read_failure_is_contained_as_audio_unavailable(self):
        proc = _FakeProc(stderr=b"", stdout=b"", returncode=None)
        proc.stderr = _BrokenStderr()
        started = time.monotonic()
        with pytest.raises(AudioUnavailable) as excinfo:
            HelperSupervisor(spawn=lambda: proc, clock=FakeClock()).start()
        assert time.monotonic() - started < 1.0
        assert excinfo.value.reason == "format_read_failed"
        assert proc.terminated is True

    def test_oversized_format_line_is_rejected_without_unbounded_read(self):
        proc = _FakeProc(stderr=b"x" * 5000, stdout=b"", returncode=None)
        with pytest.raises(AudioUnavailable) as excinfo:
            HelperSupervisor(spawn=lambda: proc, clock=FakeClock()).start()
        assert excinfo.value.reason == "no_format"
        assert proc.terminated is True

    def test_format_reader_passes_a_hard_size_bound_to_the_pipe(self):
        class RecordingStderr(io.BytesIO):
            requested = 0

            def readline(self, size=-1):
                self.requested = size
                return super().readline(size)

        proc = _FakeProc(stderr=b"", stdout=b"")
        stderr = RecordingStderr(
            b'{"event":"format","rate":48000,"channels":2,"bits":16}\n'
        )
        proc.stderr = stderr

        HelperSupervisor(spawn=lambda: proc, clock=FakeClock()).start()

        assert stderr.requested == capture_module.MAX_FORMAT_LINE_BYTES + 1

    def test_pcm_pipe_read_failure_is_contained_as_audio_unavailable(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
        )
        proc.stdout = _BrokenStdout()
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()

        with pytest.raises(AudioUnavailable) as excinfo:
            sup.pump_once()
        assert excinfo.value.reason == "capture_read_failed"

    def test_pcm_reader_exception_retires_process_and_reader(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
        )
        broken = _BrokenStdout()
        proc.stdout = broken
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()
        reader = _pcm_reader(sup)

        with pytest.raises(AudioUnavailable) as excinfo:
            sup.pump_once()

        assert excinfo.value.reason == "capture_read_failed"
        assert proc.terminated is True
        assert broken.closed is True
        assert not reader.thread.is_alive()
        assert sup._proc is None
        assert sup._pcm_reader is None

    def test_pcm_reader_rejects_a_source_that_ignores_the_requested_bound(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
        )
        oversized = _OversizedStdout()
        proc.stdout = oversized
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock(), ring_seconds=1)
        sup.start()
        ring = sup.ring

        with pytest.raises(AudioUnavailable) as excinfo:
            sup.pump_once()

        assert excinfo.value.reason == "capture_read_failed"
        assert oversized.requested == capture_module._READ_CHUNK_FRAMES * 4
        assert ring.frames_written == 0


class TestExitCodes:
    def test_real_fatal_first_line_maps_reason_without_exposing_hresult(self):
        hresult = "2290679812"
        proc = _FakeProc(
            stderr=(
                b'{"event":"fatal","reason":"unsupported_os","code":'
                + hresult.encode("ascii")
                + b"}\n"
            ),
            stdout=b"",
            returncode=4,
        )
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())

        with pytest.raises(AudioUnavailable) as excinfo:
            sup.start()

        assert excinfo.value.reason == "unsupported_os"
        assert hresult not in str(excinfo.value)

    def test_unknown_fatal_reason_uses_exit_status_without_exposing_path(self):
        secret = "C:\\Users\\bee\\private\\helper.exe"
        line = (
            '{"event":"fatal","reason":'
            + __import__("json").dumps(secret)
            + ',"code":5}\n'
        ).encode()
        proc = _FakeProc(stderr=line, stdout=b"", returncode=5)

        with pytest.raises(AudioUnavailable) as excinfo:
            HelperSupervisor(spawn=lambda: proc, clock=FakeClock()).start()

        assert excinfo.value.reason == "activation_failed"
        assert secret not in str(excinfo.value)

    def test_exit_4_is_unsupported_os(self):
        proc = _FakeProc(stderr=b"", stdout=b"", returncode=4)
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        with pytest.raises(AudioUnavailable) as excinfo:
            sup.start()
        assert excinfo.value.reason == "unsupported_os"

    def test_exit_3_is_target_gone(self):
        proc = _FakeProc(stderr=b"", stdout=b"", returncode=3)
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        with pytest.raises(AudioUnavailable) as excinfo:
            sup.start()
        assert excinfo.value.reason == "target_exited"


class TestRestartAndEpoch:
    def test_helper_eof_respawns_and_bumps_epoch(self):
        good_header = b'{"event":"format","rate":48000,"channels":2,"bits":16}\n'
        procs = [
            _FakeProc(stderr=good_header, stdout=_pcm(48, 2)),
            _FakeProc(stderr=good_header, stdout=_pcm(48, 2)),
        ]
        it = iter(procs)
        sup = HelperSupervisor(spawn=lambda: next(it), clock=FakeClock())
        sup.start()
        sup.pump_once()
        epoch0 = sup.ring.epoch
        sup.restart()  # simulated EOF/crash -> respawn
        assert sup.ring.epoch == epoch0 + 1

    def test_more_than_max_respawns_disables_audio(self):
        header = b'{"event":"format","rate":48000,"channels":2,"bits":16}\n'
        sup = HelperSupervisor(
            spawn=lambda: _FakeProc(stderr=header, stdout=b""),
            clock=FakeClock(),
        )
        sup.start()
        for _ in range(MAX_RESPAWNS):
            sup.restart()
        with pytest.raises(AudioUnavailable) as excinfo:
            sup.restart()
        assert excinfo.value.reason == "helper_unstable"

    def test_changed_format_replaces_ring_and_preserves_epoch_progression(self):
        procs = iter(
            (
                _FakeProc(
                    stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
                    stdout=_pcm(48, 2),
                ),
                _FakeProc(
                    stderr=b'{"event":"format","rate":44100,"channels":1,"bits":16}\n',
                    stdout=_pcm(44, 1),
                ),
            )
        )
        sup = HelperSupervisor(spawn=lambda: next(procs), clock=FakeClock(), ring_seconds=1)
        sup.start()
        sup.pump_once()
        old_ring = sup.ring
        old_epoch = old_ring.epoch

        sup.restart()

        assert sup.ring is not old_ring
        assert sup.ring.fmt == AudioFormat(rate=44_100, channels=1, bits=16)
        assert sup.ring.epoch == old_epoch + 1
        assert sup.ring.frames_written == 0
        assert old_ring.epoch == old_epoch + 1
        assert sup.pump_once() == 44

    def test_restart_retires_old_reader_and_discards_its_prefetched_chunk(self):
        header = b'{"event":"format","rate":48000,"channels":2,"bits":16}\n'
        old = _FakeProc(stderr=header, stdout=b"", returncode=None)
        old_stdout = _ChunkThenBlockStdout(_pcm(8, 2, value=11), old.events)
        old.stdout = old_stdout
        new = _FakeProc(stderr=header, stdout=_pcm(8, 2, value=22))
        procs = iter((old, new))
        sup = HelperSupervisor(spawn=lambda: next(procs), clock=FakeClock(), ring_seconds=1)
        sup.start()
        old_reader = _pcm_reader(sup)
        assert old_stdout.chunk_read.wait(1.0)
        assert old_stdout.entered.wait(1.0)

        sup.restart()

        assert not old_reader.thread.is_alive()
        assert sup.pump_once() == 8
        assert sup.ring.read_frames(0, 8, epoch=sup.ring.epoch) == _pcm(
            8, 2, value=22
        )
        sup.stop()

    def test_second_start_failure_retires_active_reader_and_invalidates_epoch(self):
        header = b'{"event":"format","rate":48000,"channels":2,"bits":16}\n'
        proc = _FakeProc(stderr=header, stdout=b"", returncode=None)
        stdout = _ChunkThenBlockStdout(_pcm(8, 2), proc.events)
        proc.stdout = stdout
        calls = 0

        def spawn():
            nonlocal calls
            calls += 1
            if calls == 1:
                return proc
            raise OSError("second helper missing")

        sup = HelperSupervisor(spawn=spawn, clock=FakeClock(), ring_seconds=1)
        sup.start()
        reader = _pcm_reader(sup)
        old_ring = sup.ring
        old_epoch = old_ring.epoch
        assert stdout.chunk_read.wait(1.0)
        assert stdout.entered.wait(1.0)

        with pytest.raises(AudioUnavailable) as excinfo:
            sup.start()

        assert excinfo.value.reason == "spawn_failed"
        assert not reader.thread.is_alive()
        assert old_ring.epoch == old_epoch + 1
        assert old_ring.frames_written == 0
        assert sup._proc is None
        assert sup._pcm_reader is None
        with pytest.raises(RuntimeError, match="not started"):
            _ = sup.ring


class TestStop:
    def test_stop_closes_stdin_terminates_waits_and_closes_pipes(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=_pcm(10, 2),
        )
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        sup.start()
        reader = _pcm_reader(sup)
        ring = sup.ring
        epoch = ring.epoch
        sup.stop()
        assert proc.stdin_closed is True
        assert proc.terminated is True
        assert "wait" in proc.events
        assert proc.stdout.closed is True
        assert proc.stderr.closed is True
        assert not reader.thread.is_alive()
        assert ring.epoch == epoch + 1
        assert ring.frames_written == 0

    def test_hung_stop_escalates_to_kill_then_reaps(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=b"",
            returncode=None,
            hang_on_wait=True,
        )
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        sup.start()

        sup.stop()

        lifecycle = [event for event in proc.events if event in {"terminate", "wait", "kill"}]
        assert lifecycle == ["terminate", "wait", "kill", "wait"]
        assert proc.stdout.closed is True
        assert proc.stderr.closed is True
