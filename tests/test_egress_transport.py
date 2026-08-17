"""Loopback WebSocket + status transport tests (Card 4).

Exercises :class:`beehook.egress.EgressServer`: the dependency-free loopback
WebSocket broadcaster and its ``GET /status`` endpoint. Every test binds an
ephemeral loopback port so nothing listens on the LAN.
"""

from __future__ import annotations

import base64
import os
import socket
import struct
import threading
import time
from queue import Queue

import pytest
import beehook.egress as egress

from beehook.egress import (
    MAX_WEBSOCKET_MESSAGE_BYTES,
    CoordinateTier,
    EgressConfig,
    EgressServer,
    EgressStartupError,
    StatusInfo,
    line_frame,
)
from beehook.geometry import SourceSpace, native_geometry
from beehook.model import DecodedLine, GlyphMeasurement, StreamId

from .fakes.consumer import FakeConsumer, http_get


def _line(text: str = "hello", seq: int = 1) -> DecodedLine:
    return DecodedLine(
        seq=seq,
        stream=StreamId("dialogue", "Game.exe+0x20"),
        text=text,
        encoding="cp932",
        t_first_ms=0.0,
        t_commit_ms=0.0,
    )


def _geometry():
    return native_geometry(
        sentence="hello",
        glyphs=(
            GlyphMeasurement(engine_index=2, x=100, y=200, width=20, height=30, text="hello"),
        ),
        space=SourceSpace(width=1280, height=720),
        integration_id="mages-steins-gate-steam",
    )


def _status() -> StatusInfo:
    return StatusInfo(
        profile_id="mages-steins-gate-steam",
        session_id="session-1",
        coordinate_tier=CoordinateTier.NATIVE_AND_OVERLAY,
    )


def _server(**overrides) -> EgressServer:
    config = EgressConfig(host="127.0.0.1", port=0, **overrides)
    return EgressServer(config, status=_status())


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("socket closed before complete frame")
        data.extend(chunk)
    return bytes(data)


def _recv_server_frame(sock: socket.socket) -> tuple[int, bytes]:
    first, second = _recv_exact(sock, 2)
    length = second & 0x7F
    if length == 126:
        (length,) = struct.unpack(">H", _recv_exact(sock, 2))
    elif length == 127:
        (length,) = struct.unpack(">Q", _recv_exact(sock, 8))
    return first & 0x0F, _recv_exact(sock, length)


def _raw_websocket(server: EgressServer) -> socket.socket:
    sock = socket.create_connection((server.host, server.port), timeout=2.0)
    sock.settimeout(2.0)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    sock.sendall(
        (
            f"GET / HTTP/1.1\r\nHost: {server.host}:{server.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
    )
    response = b""
    while b"\r\n\r\n" not in response:
        response += sock.recv(4096)
    assert b"101 Switching Protocols" in response
    return sock


def _raw_http_status(server: EgressServer, request: bytes) -> int:
    sock = socket.create_connection((server.host, server.port), timeout=2.0)
    sock.settimeout(2.0)
    try:
        sock.sendall(request)
        response = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            response += chunk
    finally:
        sock.close()
    return int(response.split(b" ", 2)[1])


# --- binding / lifecycle -----------------------------------------------------


def test_server_binds_loopback_by_default() -> None:
    server = _server()
    server.start()
    try:
        assert server.host == "127.0.0.1"
        assert server.port > 0
    finally:
        server.close()


def test_startup_collision_raises_egress_startup_error() -> None:
    first = _server()
    first.start()
    try:
        clash = EgressServer(
            EgressConfig(host="127.0.0.1", port=first.port), status=_status()
        )
        with pytest.raises(EgressStartupError):
            clash.start()
    finally:
        first.close()


def test_default_config_host_is_loopback_never_wildcard() -> None:
    config = EgressConfig()
    assert config.host == "127.0.0.1"
    assert config.host not in ("0.0.0.0", "::", "")


def test_hostname_bind_is_rejected_in_favor_of_a_literal_loopback() -> None:
    with pytest.raises(ValueError, match="loopback"):
        EgressConfig(host="localhost")


def test_client_count_is_bounded() -> None:
    server = _server(max_clients=1)
    server.start()
    try:
        with FakeConsumer(server.host, server.port):
            server.wait_for_clients(1, timeout=5.0)
            with pytest.raises(AssertionError, match="503"):
                FakeConsumer(server.host, server.port)
            assert server.client_count == 1
    finally:
        server.close()


def test_cross_site_websocket_origin_is_rejected() -> None:
    server = _server()
    server.start()
    try:
        with pytest.raises(AssertionError, match="403"):
            FakeConsumer(server.host, server.port, origin="https://attacker.example")
        assert server.client_count == 0
    finally:
        server.close()


def test_invalid_websocket_upgrade_is_rejected() -> None:
    server = _server()
    server.start()
    sock = socket.create_connection((server.host, server.port), timeout=5.0)
    try:
        sock.sendall(
            b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Key: not-a-valid-nonce\r\nSec-WebSocket-Version: 12\r\n\r\n"
        )
        assert b"400 Bad Request" in sock.recv(4096)
    finally:
        sock.close()
        server.close()


@pytest.mark.parametrize(
    "request_bytes, expected",
    [
        (
            b"POST /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n",
            405,
        ),
        (
            b"POST /clip/1 HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\n\r\n",
            405,
        ),
        (b"GET /status HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n", 400),
    ],
)
def test_http_routes_require_get_http_1_1(
    request_bytes: bytes, expected: int
) -> None:
    server = _server()
    server.start()
    try:
        assert _raw_http_status(server, request_bytes) == expected
    finally:
        server.close()


def test_frame_coalesced_with_upgrade_request_is_not_lost() -> None:
    server = _server()
    server.start()
    sock = socket.create_connection((server.host, server.port), timeout=5.0)
    try:
        import base64 as _base64
        import os as _os

        key = _base64.b64encode(_os.urandom(16)).decode("ascii")
        mask = _os.urandom(4)
        close_frame = b"\x88\x80" + mask
        request = (
            f"GET / HTTP/1.1\r\nHost: {server.host}:{server.port}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        sock.sendall(request + close_frame)
        assert b"101 Switching Protocols" in sock.recv(4096)
        server.wait_for_clients(0, timeout=5.0)
    finally:
        sock.close()
        server.close()


@pytest.mark.parametrize("opcode,payload", [(0x8, b"\x03"), (0x1, b"\xff")])
def test_malformed_close_or_utf8_disconnects_client(opcode: int, payload: bytes) -> None:
    server = _server()
    server.start()
    try:
        with FakeConsumer(server.host, server.port) as consumer:
            server.wait_for_clients(1, timeout=5.0)
            consumer.send_frame(opcode, payload)
            server.wait_for_clients(0, timeout=5.0)
    finally:
        server.close()


@pytest.mark.parametrize(
    "malformed",
    [
        b"\x81\x00",  # unmasked client frame
        b"\x81\xfe\x00\x01abcd\x19",  # length 1 encoded using 126
        b"\x81\xff\x00\x00\x00\x00\x00\x00\x00\x7eabcd" + b"x" * 126,
        b"\x09\x80abcd",  # fragmented ping control frame
    ],
)
def test_protocol_violations_receive_close_1002(malformed: bytes) -> None:
    server = _server()
    server.start()
    sock = _raw_websocket(server)
    try:
        server.wait_for_clients(1, timeout=2.0)
        sock.sendall(malformed)
        opcode, payload = _recv_server_frame(sock)
        assert opcode == 0x8
        assert struct.unpack(">H", payload[:2])[0] == 1002
        server.wait_for_clients(0, timeout=2.0)
    finally:
        sock.close()
        server.close()


def test_close_sends_normal_going_away_frame_1001() -> None:
    server = _server()
    server.start()
    sock = _raw_websocket(server)
    server.wait_for_clients(1, timeout=2.0)

    server.close()
    try:
        opcode, payload = _recv_server_frame(sock)
        assert opcode == 0x8
        assert struct.unpack(">H", payload[:2])[0] == 1001
    finally:
        sock.close()


def test_close_rejects_an_accept_that_races_the_connection_snapshot() -> None:
    server = _server()
    accepted_before_spawn = threading.Event()
    release_spawn = threading.Event()
    worker_started = threading.Event()
    release_worker = threading.Event()
    original_spawn = server._spawn

    def blocked_connection(_conn):
        worker_started.set()
        release_worker.wait(2.0)

    server._serve_connection = blocked_connection  # type: ignore[method-assign]

    def delayed_spawn(target, *args, **kwargs):
        if target is blocked_connection:
            accepted_before_spawn.set()
            assert release_spawn.wait(2.0)
        return original_spawn(target, *args, **kwargs)

    server._spawn = delayed_spawn  # type: ignore[method-assign]
    server.start()
    sock = socket.create_connection((server.host, server.port), timeout=2.0)
    assert accepted_before_spawn.wait(1.0)
    closer = threading.Thread(target=server.close)
    closer.start()
    try:
        release_spawn.set()
        closer.join(timeout=3.0)
        assert not closer.is_alive()
        assert not worker_started.is_set()
        assert server.active_connection_count == 0
        assert server.pending_handshake_count == 0
        assert server.worker_thread_count == 0
        assert server._accept_thread is None or not server._accept_thread.is_alive()
    finally:
        release_worker.set()
        release_spawn.set()
        closer.join(timeout=3.0)
        sock.close()
        server.close()


def test_server_can_restart_after_close() -> None:
    server = _server()
    server.start()
    server.close()
    server.start()
    try:
        assert http_get(server.host, server.port, "/status")["status"] == 200
    finally:
        server.close()


def test_close_disconnects_an_incomplete_handshake() -> None:
    server = _server()
    server.start()
    sock = socket.create_connection((server.host, server.port), timeout=5.0)
    sock.settimeout(1.0)
    deadline = time.monotonic() + 5.0
    while server.pending_handshake_count != 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert server.pending_handshake_count == 1
    server.close()
    try:
        assert sock.recv(1) == b""
    finally:
        sock.close()


def test_all_http_and_handshake_connections_share_a_hard_worker_cap() -> None:
    server = _server(max_connections=2)
    server.start()
    sockets: list[socket.socket] = []
    try:
        for _ in range(2):
            sock = socket.create_connection((server.host, server.port), timeout=2.0)
            sock.settimeout(2.0)
            sockets.append(sock)
        deadline = time.monotonic() + 2.0
        while server.active_connection_count != 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.active_connection_count == 2
        assert server.worker_thread_count <= 2

        overflow = socket.create_connection((server.host, server.port), timeout=2.0)
        overflow.settimeout(2.0)
        sockets.append(overflow)
        assert overflow.recv(1) == b""
        assert server.active_connection_count == 2
        assert server.worker_thread_count <= 2
    finally:
        for sock in sockets:
            sock.close()
        server.close()


# --- broadcast ---------------------------------------------------------------


def test_two_consumers_each_receive_one_equivalent_frame() -> None:
    server = _server()
    server.start()
    try:
        with FakeConsumer(server.host, server.port) as a, FakeConsumer(
            server.host, server.port
        ) as b:
            server.wait_for_clients(2, timeout=5.0)
            result = line_frame(
                process_path="D:\\games\\Game.exe", line=_line(), geometry=_geometry()
            )
            server.broadcast(result)
            frame_a = a.recv_json()
            frame_b = b.recv_json()
            assert frame_a == frame_b
            assert frame_a["sentence"] == "hello"
            assert frame_a["type"] == "copyText"
            assert frame_a["dict_from_ocr"]["bypass_ocr"] is True
    finally:
        server.close()


def test_oversized_geometry_degrades_and_broadcasts_text_exactly_once() -> None:
    from beehook.geometry import MAX_GLYPHS
    from beehook.gsm_compat import native_geometry_payload
    from tests.contract import validate_native_geometry

    glyph_text = "\U0001f600" * 16
    geometry = native_geometry(
        sentence="line",
        glyphs=tuple(
            GlyphMeasurement(
                engine_index=index,
                x=-30000,
                y=-30000 + (index % 2) * 13,
                width=4096,
                height=1,
                text=glyph_text,
            )
            for index in range(MAX_GLYPHS)
        ),
        space=SourceSpace(width=16384, height=16384),
        integration_id="\U0001f600" * 64,
    )
    assert len(geometry.lines) == MAX_GLYPHS
    validate_native_geometry(native_geometry_payload(geometry))
    result = line_frame(
        process_path="D:\\games\\Game.exe",
        line=_line("line"),
        geometry=geometry,
    )
    server = _server()
    server.start()
    try:
        with FakeConsumer(server.host, server.port) as consumer:
            server.wait_for_clients(1, timeout=5.0)
            server.broadcast(result)
            assert consumer.recv_json()["sentence"] == "line"
            consumer._sock.settimeout(0.1)
            with pytest.raises(socket.timeout):
                consumer.recv_text()
    finally:
        server.close()


def test_consumer_can_reconnect_and_receive_the_next_frame() -> None:
    server = _server()
    server.start()
    try:
        first = FakeConsumer(server.host, server.port)
        server.wait_for_clients(1, timeout=5.0)
        first.close()
        server.wait_for_clients(0, timeout=5.0)

        second = FakeConsumer(server.host, server.port)
        try:
            server.wait_for_clients(1, timeout=5.0)
            server.broadcast(line_frame(process_path="D:\\g\\Game.exe", line=_line("再接続")))
            assert second.recv_json()["sentence"] == "再接続"
        finally:
            second.close()
    finally:
        server.close()


def test_slow_client_is_bounded_and_does_not_block_a_fast_client() -> None:
    # A tiny per-client send queue: a consumer that never reads loses its oldest
    # queued lines, while staying connected and never blocking the fast reader.
    server = _server(send_queue_max=4)
    server.start()
    try:
        slow = socket.create_connection((server.host, server.port), timeout=5.0)
        try:
            # Complete only the handshake for the slow client, then never read.
            _handshake_only(slow, server.host, server.port)
            with FakeConsumer(server.host, server.port) as fast:
                server.wait_for_clients(2, timeout=5.0)
                received: list[dict] = []
                stop_reader = threading.Event()

                def read_fast() -> None:
                    try:
                        while not stop_reader.is_set():
                            received.append(fast.recv_json())
                    except (ConnectionError, OSError):
                        return

                reader = threading.Thread(target=read_fast, daemon=True)
                reader.start()
                large_suffix = "x" * 65536
                for i in range(200):
                    server.broadcast(
                        line_frame(
                            process_path="D:\\g\\Game.exe",
                            line=_line(f"line{i}:{large_suffix}", seq=i + 1),
                        )
                    )
                    if server.dropped_frames:
                        break
                assert server.client_count == 2
                assert server.dropped_clients == 0
                assert server.dropped_frames >= 1
                assert server.send_queue_drop_warnings >= 1
                # Fast client keeps receiving despite the stalled peer.
                server.broadcast(
                    line_frame(process_path="D:\\g\\Game.exe", line=_line("after-drop"))
                )
                deadline = time.monotonic() + 5.0
                while not received and time.monotonic() < deadline:
                    time.sleep(0.01)
                while not any(item["sentence"] == "after-drop" for item in received) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert any(item["sentence"] == "after-drop" for item in received)
                stop_reader.set()
        finally:
            slow.close()
    finally:
        server.close()


def test_broadcast_is_nonblocking_drop_oldest_for_all_16_clients() -> None:
    server = _server(send_queue_max=2, max_clients=16)
    sockets: list[tuple[socket.socket, socket.socket]] = []
    clients: list[egress._Client] = []
    try:
        for _ in range(16):
            left, right = socket.socketpair()
            sockets.append((left, right))
            client = egress._Client(left, Queue(maxsize=2))
            client.queue.put_nowait(b"oldest")
            client.queue.put_nowait(b"newer")
            clients.append(client)
        with server._lock:
            server._clients.update(clients)

        started = time.monotonic()
        server.broadcast(
            line_frame(
                process_path="D:\\g\\Game.exe",
                line=_line("newest", seq=99),
            )
        )
        elapsed = time.monotonic() - started

        assert elapsed < 0.1
        assert server.client_count == 16
        assert server.dropped_clients == 0
        assert server.dropped_frames == 16
        assert server.send_queue_drop_warnings == 16
        for client in clients:
            assert client.queue.get_nowait() == b"newer"
            queued = client.queue.get_nowait()
            assert b'"sentence":"newest"' in queued
    finally:
        server.close()
        for left, right in sockets:
            left.close()
            right.close()


def test_send_queue_byte_cap_drops_oldest_even_below_frame_count() -> None:
    queue_bytes = MAX_WEBSOCKET_MESSAGE_BYTES + 10
    server = _server(
        send_queue_max=256,
        send_queue_max_bytes=queue_bytes,
    )
    left, right = socket.socketpair()
    client = egress._Client(left, Queue(maxsize=256))
    try:
        with server._lock:
            server._clients.add(client)

        large = "x" * 700_000
        server.broadcast(
            line_frame(process_path="D:\\g\\Game.exe", line=_line(large, seq=1))
        )
        server.broadcast(
            line_frame(process_path="D:\\g\\Game.exe", line=_line(large, seq=2))
        )

        assert client.queue.qsize() == 1
        assert client.queued_bytes <= queue_bytes
        assert b'"seq":2' in client.queue.get_nowait()
        assert server.dropped_frames == 1
    finally:
        server.close()
        left.close()
        right.close()


def _handshake_only(sock: socket.socket, host: str, port: int) -> None:
    import base64
    import os

    key = base64.b64encode(os.urandom(16)).decode("ascii")
    sock.sendall(
        (
            f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\n"
            f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
    )
    # Drain the handshake response only.
    sock.settimeout(5.0)
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk


# --- GET /status -------------------------------------------------------------


def test_status_endpoint_reports_profile_session_and_tier() -> None:
    server = _server()
    server.start()
    try:
        response = http_get(server.host, server.port, "/status")
        assert response["status"] == 200
        body = response["body"]
        assert body["profile"] == "mages-steins-gate-steam"
        assert body["session"] == "session-1"
        assert body["coordinate_tier"] == "native+overlay"
    finally:
        server.close()


def test_status_never_leaks_secrets_or_live_addresses() -> None:
    server = _server()
    server.start()
    try:
        import json as _json

        response = http_get(server.host, server.port, "/status")
        blob = _json.dumps(response["body"])
        # No live bind address / port / process path leaks into status.
        assert str(server.port) not in blob
        assert "127.0.0.1" not in blob
        assert "process_path" not in blob
    finally:
        server.close()


def test_status_reports_last_diagnostic_without_addresses() -> None:
    server = _server()
    server.start()
    try:
        # Broadcasting a broken-geometry frame records a last diagnostic.
        class _Broken:
            pass

        result = line_frame(
            process_path="D:\\g\\Game.exe", line=_line(), geometry=_Broken()  # type: ignore[arg-type]
        )
        server.broadcast(result)
        body = http_get(server.host, server.port, "/status")["body"]
        assert body["last_diagnostic"]["code"] == "geometry-serialize"
    finally:
        server.close()


def test_status_coordinate_tier_tracks_the_last_broadcast() -> None:
    server = _server()
    server.start()
    try:
        server.broadcast(line_frame(process_path="D:\\g\\Game.exe", line=_line("plain")))
        body = http_get(server.host, server.port, "/status")["body"]
        assert body["coordinate_tier"] == "text-only"
    finally:
        server.close()


def test_unknown_path_returns_404() -> None:
    server = _server()
    server.start()
    try:
        response = http_get(server.host, server.port, "/nope")
        assert response["status"] == 404
    finally:
        server.close()


# --- optional clipboard ------------------------------------------------------


def test_clipboard_enabled_uses_platform_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    written: list[str] = []
    monkeypatch.setattr(egress, "_write_clipboard", written.append, raising=False)
    server = _server(clipboard=True)

    server.broadcast(line_frame(process_path="D:\\g\\Game.exe", line=_line("copy me")))

    assert written == ["copy me"]


def test_clipboard_rejects_embedded_nul_without_truncating_delivery() -> None:
    written: list[str] = []
    server = EgressServer(
        EgressConfig(clipboard=True), status=_status(), clipboard_writer=written.append
    )

    server.broadcast(line_frame(process_path="D:\\g\\Game.exe", line=_line("a\0b")))

    assert written == []
    assert server._status_body()["last_diagnostic"]["code"] == "clipboard-write"


def test_clipboard_failure_does_not_suppress_websocket_delivery() -> None:
    def fail(_text: str) -> None:
        raise OSError("clipboard unavailable")

    server = EgressServer(
        EgressConfig(host="127.0.0.1", port=0, clipboard=True),
        status=_status(),
        clipboard_writer=fail,
    )
    server.start()
    try:
        with FakeConsumer(server.host, server.port) as consumer:
            server.wait_for_clients(1, timeout=5.0)
            server.broadcast(line_frame(process_path="D:\\g\\Game.exe", line=_line("still sent")))
            assert consumer.recv_json()["sentence"] == "still sent"
            diagnostic = http_get(server.host, server.port, "/status")["body"]["last_diagnostic"]
            assert diagnostic["code"] == "clipboard-write"
            assert "line was delivered" in diagnostic["message"]
            assert "Copy it from your consumer" in diagnostic["message"]
    finally:
        server.close()
