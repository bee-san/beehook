"""GET /clip/{seq} route tests (plan Part 8 HTTP surface).

Wires a :class:`beehook.audio.clip.ClipStore` into the loopback egress server
and exercises the frozen 200/202/404 contract over the real socket, plus the
"no path joined from request input" guard and the audio-disabled default.
"""

from __future__ import annotations

from io import BytesIO
import socket
import threading
from pathlib import Path


from beehook.audio.clip import (
    MAX_CLIP_RESPONSE_BYTES,
    ClipHttpStream,
    ClipStore,
)
from beehook.audio.encode import EncodedClip
from beehook.audio.trim import WindowBounds
from beehook.egress import CoordinateTier, EgressConfig, EgressServer, StatusInfo

from .fakes.consumer import http_get_raw


def _status() -> StatusInfo:
    return StatusInfo(profile_id="p", session_id="s", coordinate_tier=CoordinateTier.TEXT_ONLY)


def _server(clip_store: ClipStore | None = None) -> EgressServer:
    return EgressServer(EgressConfig(port=0), status=_status(), clip_store=clip_store)


def _ready(tmp_path: Path, seq: int, fmt: str = "opus") -> EncodedClip:
    path = tmp_path / f"{seq:06d}.{fmt}"
    path.write_bytes(b"OggS-real-body")
    return EncodedClip(seq=seq, path=path, format=fmt)


class TestClipRoute:
    def test_ready_clip_returns_200_with_body_and_type(self, tmp_path: Path):
        store = ClipStore(audio_dir=tmp_path)
        store.mark_ready(_ready(tmp_path, 5), window=WindowBounds(0.0, 100.0), duration_ms=90.0, trimmed=True)
        server = _server(store)
        server.start()
        try:
            resp = http_get_raw(server.host, server.port, "/clip/5")
            assert resp["status"] == 200
            assert resp["body"] == b"OggS-real-body"
            assert resp["content_type"] == "audio/ogg"
        finally:
            server.close()

    def test_pending_clip_returns_202_empty(self, tmp_path: Path):
        store = ClipStore(audio_dir=tmp_path)
        store.mark_pending(9)
        server = _server(store)
        server.start()
        try:
            resp = http_get_raw(server.host, server.port, "/clip/9")
            assert resp["status"] == 202
            assert resp["body"] == b""
        finally:
            server.close()

    def test_unknown_clip_returns_404(self, tmp_path: Path):
        server = _server(ClipStore(audio_dir=tmp_path))
        server.start()
        try:
            assert http_get_raw(server.host, server.port, "/clip/123")["status"] == 404
        finally:
            server.close()

    def test_non_integer_seq_returns_404_and_joins_no_path(self, tmp_path: Path):
        server = _server(ClipStore(audio_dir=tmp_path))
        server.start()
        try:
            resp = http_get_raw(server.host, server.port, "/clip/../etc/passwd")
            assert resp["status"] == 404
        finally:
            server.close()

    def test_clip_route_404_when_audio_disabled(self):
        server = _server(clip_store=None)  # audio disabled: no store
        server.start()
        try:
            assert http_get_raw(server.host, server.port, "/clip/1")["status"] == 404
        finally:
            server.close()

    def test_status_route_still_works_with_a_store(self, tmp_path: Path):
        from .fakes.consumer import http_get

        server = _server(ClipStore(audio_dir=tmp_path))
        server.start()
        try:
            assert http_get(server.host, server.port, "/status")["status"] == 200
        finally:
            server.close()

    def test_concurrent_clip_reads_are_capped_and_overflow_is_explicit_503(self):
        class BlockingStore:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()
                self.calls = 0
                self.lock = threading.Lock()

            def state(self, _seq: int) -> str:
                return "ready"

            def open_for_http(self, _seq: int) -> ClipHttpStream:
                with self.lock:
                    self.calls += 1
                self.entered.set()
                self.release.wait(2.0)
                return ClipHttpStream(
                    200,
                    handle=BytesIO(b"audio"),
                    length=5,
                    content_type="audio/ogg",
                )

        store = BlockingStore()
        server = EgressServer(
            EgressConfig(port=0, max_connections=4, max_clip_reads=1),
            status=_status(),
            clip_store=store,  # type: ignore[arg-type]
        )
        server.start()
        first: list[dict] = []
        worker = threading.Thread(
            target=lambda: first.append(http_get_raw(server.host, server.port, "/clip/1")),
            daemon=True,
        )
        worker.start()
        try:
            assert store.entered.wait(1.0)
            overflow = http_get_raw(server.host, server.port, "/clip/2")
            assert overflow["status"] == 503
            assert overflow["body"] == b""
            assert store.calls == 1
        finally:
            store.release.set()
            worker.join(timeout=2.0)
            server.close()

        assert first[0]["status"] == 200
        assert first[0]["body"] == b"audio"

    def test_clip_slot_remains_held_until_the_response_send_finishes(self):
        class CountingStore:
            def __init__(self):
                self.calls = 0
                self.lock = threading.Lock()

            def state(self, _seq: int) -> str:
                return "ready"

            def open_for_http(self, _seq: int) -> ClipHttpStream:
                with self.lock:
                    self.calls += 1
                return ClipHttpStream(
                    200,
                    handle=BytesIO(b"audio"),
                    length=5,
                    content_type="audio/ogg",
                )

        store = CountingStore()
        server = EgressServer(
            EgressConfig(port=0, max_connections=4, max_clip_reads=1),
            status=_status(),
            clip_store=store,  # type: ignore[arg-type]
        )
        send_entered = threading.Event()
        release_send = threading.Event()
        original_send = server._send_http_stream

        def blocking_send(conn, stream):
            if stream.status == 200 and not send_entered.is_set():
                send_entered.set()
                assert release_send.wait(2.0)
            return original_send(conn, stream)

        server._send_http_stream = blocking_send  # type: ignore[method-assign]
        server.start()
        first: list[dict] = []
        worker = threading.Thread(
            target=lambda: first.append(
                http_get_raw(server.host, server.port, "/clip/1")
            ),
            daemon=True,
        )
        worker.start()
        try:
            assert send_entered.wait(1.0)
            overflow = http_get_raw(server.host, server.port, "/clip/2")
            assert overflow["status"] == 503
            assert store.calls == 1
        finally:
            release_send.set()
            worker.join(timeout=2.0)
            server.close()

        assert first[0]["status"] == 200

    def test_pending_and_unknown_bypass_full_ready_read_slots(
        self, tmp_path: Path
    ):
        store = ClipStore(audio_dir=tmp_path)
        for seq in (1, 2):
            store.mark_ready(
                _ready(tmp_path, seq),
                window=WindowBounds(0.0, 100.0),
                duration_ms=90.0,
                trimmed=True,
            )
        store.mark_pending(3)
        opened: list[int] = []
        original_open = store.open_for_http

        def tracked_open(seq: int) -> ClipHttpStream:
            opened.append(seq)
            return original_open(seq)

        store.open_for_http = tracked_open  # type: ignore[method-assign]
        server = EgressServer(
            EgressConfig(port=0, max_connections=6, max_clip_reads=1),
            status=_status(),
            clip_store=store,
        )
        send_entered = threading.Event()
        release_send = threading.Event()
        original_send = server._send_http_stream

        def blocking_send(conn, stream):
            if not send_entered.is_set():
                send_entered.set()
                assert release_send.wait(2.0)
            return original_send(conn, stream)

        server._send_http_stream = blocking_send  # type: ignore[method-assign]
        server.start()
        first: list[dict] = []
        worker = threading.Thread(
            target=lambda: first.append(
                http_get_raw(server.host, server.port, "/clip/1")
            ),
            daemon=True,
        )
        worker.start()
        try:
            assert send_entered.wait(1.0)
            pending = http_get_raw(server.host, server.port, "/clip/3")
            unknown = http_get_raw(server.host, server.port, "/clip/4")
            ready = http_get_raw(server.host, server.port, "/clip/2")

            assert pending["status"] == 202
            assert pending["body"] == b""
            assert unknown["status"] == 404
            assert unknown["body"] == b""
            assert ready["status"] == 503
            assert ready["body"] == b""
            assert opened == [1]
        finally:
            release_send.set()
            worker.join(timeout=2.0)
            server.close()

        assert first[0]["status"] == 200
        assert first[0]["body"] == b"OggS-real-body"

    def test_binary_response_sends_headers_and_body_in_bounded_separate_writes(self):
        class RecordingSocket:
            def __init__(self):
                self.calls: list[bytes] = []

            def sendall(self, data: bytes):
                self.calls.append(data)

            def shutdown(self, _how):
                pass

            def close(self):
                pass

        conn = RecordingSocket()
        body = b"x" * (1024 * 1024)

        EgressServer._send_http_bytes(  # type: ignore[arg-type]
            conn,
            200,
            body,
            "audio/ogg",
        )

        assert conn.calls[0].startswith(b"HTTP/1.1 200")
        assert len(conn.calls[0]) < 1024
        assert b"".join(conn.calls[1:]) == body
        assert max(map(len, conn.calls[1:])) <= 64 * 1024

    def test_production_clip_stream_reads_only_fixed_size_chunks(self):
        body = b"a" * (3 * 64 * 1024 + 17)

        class TrackingHandle:
            def __init__(self):
                self.offset = 0
                self.requests: list[int] = []
                self.closed = False

            def read(self, size: int) -> bytes:
                self.requests.append(size)
                chunk = body[self.offset : self.offset + size]
                self.offset += len(chunk)
                return chunk

            def close(self):
                self.closed = True

        handle = TrackingHandle()

        class StreamingStore:
            def state(self, _seq: int) -> str:
                return "ready"

            def open_for_http(self, _seq: int) -> ClipHttpStream:
                return ClipHttpStream(
                    200,
                    handle=handle,  # type: ignore[arg-type]
                    length=len(body),
                    content_type="audio/ogg",
                )

        server = EgressServer(
            EgressConfig(port=0, max_clip_reads=1),
            status=_status(),
            clip_store=StreamingStore(),  # type: ignore[arg-type]
        )
        server.start()
        try:
            response = http_get_raw(server.host, server.port, "/clip/1")
        finally:
            server.close()

        assert response["status"] == 200
        assert response["body"] == body
        assert handle.requests
        assert max(handle.requests) <= 64 * 1024
        assert handle.closed is True

    def test_configured_clip_concurrency_has_a_finite_memory_ceiling(self):
        assert MAX_CLIP_RESPONSE_BYTES * 4 <= 32 * 1024 * 1024

    def test_active_http_clip_read_remains_inside_global_connection_cap(self):
        class BlockingStore:
            def __init__(self):
                self.entered = threading.Event()
                self.release = threading.Event()

            def state(self, _seq: int) -> str:
                return "ready"

            def open_for_http(self, _seq: int) -> ClipHttpStream:
                self.entered.set()
                self.release.wait(2.0)
                return ClipHttpStream(404)

        store = BlockingStore()
        server = EgressServer(
            EgressConfig(port=0, max_connections=1, max_clip_reads=1),
            status=_status(),
            clip_store=store,  # type: ignore[arg-type]
        )
        server.start()
        worker = threading.Thread(
            target=lambda: http_get_raw(server.host, server.port, "/clip/1"),
            daemon=True,
        )
        worker.start()
        overflow: socket.socket | None = None
        try:
            assert store.entered.wait(1.0)
            assert server.pending_handshake_count == 0
            assert server.active_connection_count == 1
            overflow = socket.create_connection((server.host, server.port), timeout=2.0)
            overflow.settimeout(2.0)
            assert overflow.recv(1) == b""
            assert server.active_connection_count == 1
            assert server.worker_thread_count == 1
        finally:
            if overflow is not None:
                overflow.close()
            store.release.set()
            worker.join(timeout=2.0)
            server.close()
