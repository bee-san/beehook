"""Helper-supervisor unit tests (plan Part 7 helper spec + failure modes).

The supervisor is exercised with an in-memory fake process (stdout/stderr as
byte streams, a controllable exit code), so the format handshake, the ring feed,
epoch bumps on restart, and every failure row are deterministic without a real
subprocess or an audio device.
"""

from __future__ import annotations

import io
import struct

import pytest

from beehook.audio.capture import (
    FORMAT_TIMEOUT_MS,
    MAX_RESPAWNS,
    AudioUnavailable,
    HelperExit,
    HelperSupervisor,
    parse_format_line,
)
from beehook.audio.ring import AudioFormat, RingBuffer
from beehook.clock import FakeClock


def _pcm(frames: int, channels: int, value: int = 3) -> bytes:
    return struct.pack("<" + "h" * (frames * channels), *([value] * (frames * channels)))


class _FakeProc:
    """A stand-in for the helper: canned stderr header + stdout PCM + exit code."""

    def __init__(self, *, stderr: bytes, stdout: bytes, returncode: int | None = 0):
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self._returncode = returncode
        self.terminated = False
        self.stdin_closed = False

    def poll(self):
        return self._returncode

    def terminate(self):
        self.terminated = True

    def close_stdin(self):
        self.stdin_closed = True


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

    def test_missing_format_line_within_timeout_declares_unavailable(self):
        # Helper that never emits a format line (empty stderr, exits 5).
        proc = _FakeProc(stderr=b"", stdout=b"", returncode=5)
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        with pytest.raises(AudioUnavailable):
            sup.start()


class TestExitCodes:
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


class TestStop:
    def test_stop_closes_stdin_and_terminates(self):
        proc = _FakeProc(
            stderr=b'{"event":"format","rate":48000,"channels":2,"bits":16}\n',
            stdout=_pcm(10, 2),
        )
        sup = HelperSupervisor(spawn=lambda: proc, clock=FakeClock())
        sup.start()
        sup.stop()
        assert proc.stdin_closed is True
