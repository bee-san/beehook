"""Loopback WebSocket + status transport tests (Card 4).

Exercises :class:`beehook.egress.EgressServer`: the dependency-free loopback
WebSocket broadcaster and its ``GET /status`` endpoint. Every test binds an
ephemeral loopback port so nothing listens on the LAN.
"""

from __future__ import annotations

import socket
import threading
import time

import pytest
import beehook.egress as egress

from beehook.clock import FakeClock
from beehook.egress import (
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
    # A tiny per-client send queue: a consumer that never reads is dropped once
    # its backlog exceeds the bound, and the fast reader still gets its frames.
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
                    if server.dropped_clients:
                        break
                # The slow client is eventually dropped (bounded backpressure).
                server.wait_for_clients(1, timeout=5.0)
                assert server.dropped_clients >= 1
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
