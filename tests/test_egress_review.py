"""Independent-review regressions for the loopback egress transport."""

from __future__ import annotations

import base64
import os
import socket
import struct
import threading
import time
from collections.abc import Iterable
from typing import Any, cast

import pytest
import beehook.egress as egress_module

from beehook.egress import (
    CoordinateTier,
    EgressConfig,
    EgressServer,
    EgressStartupError,
    StatusInfo,
)


def _status() -> StatusInfo:
    return StatusInfo(
        profile_id="review",
        session_id="review-session",
        coordinate_tier=CoordinateTier.TEXT_ONLY,
    )


def _server(*, host: str = "127.0.0.1", **overrides: object) -> EgressServer:
    return EgressServer(
        EgressConfig(host=host, port=0, **overrides),
        status=_status(),
    )


def _wait_for(predicate, *, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise TimeoutError("condition did not become true")
        time.sleep(0.01)


def _read_http_response(sock: socket.socket) -> bytes:
    response = bytearray()
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            return bytes(response)
        response.extend(chunk)


def _raw_http(server: EgressServer, request: bytes) -> bytes:
    sock = socket.create_connection((server.host, server.port), timeout=1.0)
    sock.settimeout(1.0)
    try:
        sock.sendall(request)
        return _read_http_response(sock)
    finally:
        sock.close()


def _http_status(response: bytes) -> int:
    return int(response.split(b"\r\n", 1)[0].split(b" ", 2)[1])


def _upgrade_request(
    server: EgressServer,
    *,
    request_line: str = "GET / HTTP/1.1",
    headers: Iterable[tuple[str, str]] = (),
) -> bytes:
    default_headers = [
        ("Host", f"{server.host}:{server.port}"),
        ("Upgrade", "websocket"),
        ("Connection", "Upgrade"),
        ("Sec-WebSocket-Key", base64.b64encode(os.urandom(16)).decode("ascii")),
        ("Sec-WebSocket-Version", "13"),
    ]
    replacements = {name.lower() for name, _ in headers}
    merged = [
        (name, value)
        for name, value in default_headers
        if name.lower() not in replacements
    ]
    merged.extend(headers)
    lines = [request_line, *(f"{name}: {value}" for name, value in merged)]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")


def _raw_websocket(server: EgressServer) -> socket.socket:
    sock = socket.create_connection((server.host, server.port), timeout=1.0)
    sock.settimeout(1.0)
    sock.sendall(_upgrade_request(server))
    response = bytearray()
    while b"\r\n\r\n" not in response:
        response.extend(sock.recv(4096))
    assert _http_status(response) == 101
    return sock


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("socket closed before a complete frame arrived")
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


def _masked_frame(
    opcode: int,
    payload: bytes,
    *,
    fin: bool = True,
) -> bytes:
    mask = os.urandom(4)
    first = (0x80 if fin else 0) | opcode
    length = len(payload)
    if length < 126:
        header = bytes((first, 0x80 | length))
    elif length <= 0xFFFF:
        header = bytes((first, 0xFE)) + struct.pack(">H", length)
    else:
        header = bytes((first, 0xFF)) + struct.pack(">Q", length)
    masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    return header + mask + masked


def _assert_close_code(
    server: EgressServer,
    raw_frame: bytes,
    code: int,
    *,
    timeout: float = 0.5,
) -> None:
    sock = _raw_websocket(server)
    try:
        server.wait_for_clients(1, timeout=1.0)
        sock.settimeout(timeout)
        started = time.monotonic()
        sock.sendall(raw_frame)
        opcode, payload = _recv_server_frame(sock)
        assert time.monotonic() - started < timeout
        assert opcode == 0x8
        assert struct.unpack(">H", payload[:2])[0] == code
    finally:
        sock.close()
        server.wait_for_clients(0, timeout=1.0)


def test_start_failure_after_accept_thread_started_rolls_back_and_restarts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server()
    original_start = threading.Thread.start
    injected = False
    failed_ports: list[int] = []

    def start_then_fail(thread: threading.Thread) -> None:
        nonlocal injected
        if thread.name == "beehook-egress-accept" and not injected:
            injected = True
            original_start(thread)
            failed_ports.append(server.port)
            raise RuntimeError("injected post-listen startup failure")
        original_start(thread)

    monkeypatch.setattr(threading.Thread, "start", start_then_fail)
    try:
        with pytest.raises(EgressStartupError):
            server.start()
    finally:
        monkeypatch.undo()

    assert server._listener is None
    assert server._accept_thread is None
    assert server.active_connection_count == 0
    assert server.worker_thread_count == 0
    assert len(failed_ports) == 1
    probe = socket.socket(socket.AF_INET)
    try:
        probe.bind((server.host, failed_ports[0]))
    finally:
        probe.close()

    for _ in range(2):
        server.start()
        try:
            response = _raw_http(
                server,
                (
                    f"GET /status HTTP/1.1\r\n"
                    f"Host: {server.host}:{server.port}\r\n\r\n"
                ).encode("ascii"),
            )
            assert _http_status(response) == 200
        finally:
            server.close()
        assert server._accept_thread is None


@pytest.mark.parametrize(
    ("host", "family"),
    [
        ("127.0.0.1", socket.AF_INET),
        ("::1", socket.AF_INET6),
        ("0:0:0:0:0:0:0:1", socket.AF_INET6),
    ],
)
def test_literal_loopback_range_binds_with_matching_address_family(
    host: str,
    family: socket.AddressFamily,
) -> None:
    server = _server(host=host)
    server.start()
    try:
        assert server._listener is not None
        assert server._listener.family == family
        assert _http_status(
            _raw_http(
                server,
                (
                    f"GET /status HTTP/1.1\r\n"
                    f"Host: {server.host}:{server.port}\r\n\r\n"
                ).encode("ascii"),
            )
        ) == 200
    finally:
        server.close()


def test_unassigned_literal_loopback_is_accepted_without_requiring_an_interface() -> None:
    config = EgressConfig(host="127.0.0.2")

    assert config.host == "127.0.0.2"


def test_protocol_close_drain_has_an_absolute_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DrippingSocket:
        def __init__(self) -> None:
            self.timeouts: list[float] = []
            self.recv_calls = 0

        def shutdown(self, how: int) -> None:
            assert how == socket.SHUT_WR

        def settimeout(self, timeout: float) -> None:
            self.timeouts.append(timeout)

        def recv(self, size: int) -> bytes:
            self.recv_calls += 1
            return b"x"

    sock = DrippingSocket()
    timestamps = iter((0.0, 0.01, 0.03, 0.06))
    monkeypatch.setattr(egress_module.time, "monotonic", lambda: next(timestamps))

    client = type("Client", (), {"sock": sock})()
    EgressServer._drain_after_websocket_close(cast(Any, client))

    assert sock.recv_calls == 2
    assert sock.timeouts == pytest.approx([0.04, 0.02])


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "LOCALHOST",
        "",
        "0.0.0.0",
        "::",
        "192.168.1.2",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::1%lo",
        "127.0.0.1.example",
        "2130706433",
        "[::1]",
    ],
)
def test_nonliteral_or_nonloopback_bind_hosts_are_rejected(host: str) -> None:
    with pytest.raises(ValueError, match="loopback"):
        EgressConfig(host=host)


@pytest.mark.parametrize(
    "raw_request",
    [
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\nContent-Length: 0\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 0\r\nContent-Length: 1\r\n\r\nX",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 1\r\n\r\nX",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: nope\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: -1\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: first\r\nHost: second\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\n continuation\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nBroken-Header\r\n\r\n",
        b"GET /status HTTP/1.1\r\n\r\n",
        b"G@T /status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n",
        b"GET /status HTTP/1.x\r\nHost: 127.0.0.1\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost : 127.0.0.1\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close,\r\n\r\n",
        b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: Upgrade\r\n\r\n",
    ],
)
def test_ambiguous_or_malformed_http_is_rejected_before_routing(
    raw_request: bytes,
) -> None:
    server = _server()
    server.start()
    try:
        assert _http_status(_raw_http(server, raw_request)) == 400
    finally:
        server.close()


def test_http_get_with_unframed_bytes_after_headers_is_not_routed() -> None:
    server = _server()
    server.start()
    try:
        request = (
            b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            b"GET /status HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
        )
        assert _http_status(_raw_http(server, request)) == 400
    finally:
        server.close()


@pytest.mark.parametrize(
    ("request_line", "headers"),
    [
        (
            "GET / HTTP/1.1",
            [
                ("Sec-WebSocket-Key", base64.b64encode(b"a" * 16).decode("ascii")),
                ("Sec-WebSocket-Key", base64.b64encode(b"b" * 16).decode("ascii")),
            ],
        ),
        ("GET / HTTP/1.1", [("Sec-WebSocket-Key", "not-base64!")]),
        ("GET / HTTP/1.1", [("Sec-WebSocket-Key", "AAAAAAAAAAAAAAAAAAAAAB==")]),
        (
            "GET / HTTP/1.1",
            [("Sec-WebSocket-Key", base64.b64encode(b"a" * 15).decode("ascii"))],
        ),
        (
            "GET / HTTP/1.1",
            [("Sec-WebSocket-Key", base64.b64encode(b"a" * 17).decode("ascii"))],
        ),
        ("GET / HTTP/1.0", []),
        ("GET / HTTP/1.1", [("Connection", "keep-alive, Upgrade,")]),
        ("GET / HTTP/1.1", [("Connection", "Up grader")]),
        ("GET / HTTP/1.1", [("Upgrade", "websocket/13")]),
        (
            "GET / HTTP/1.1",
            [("Sec-WebSocket-Version", "12, 13")],
        ),
        (
            "GET / HTTP/1.1",
            [("Upgrade", "websocket"), ("Upgrade", "websocket")],
        ),
    ],
)
def test_invalid_websocket_upgrade_is_rejected_with_400(
    request_line: str,
    headers: list[tuple[str, str]],
) -> None:
    server = _server()
    server.start()
    try:
        response = _raw_http(
            server,
            _upgrade_request(server, request_line=request_line, headers=headers),
        )
        assert _http_status(response) == 400
        assert server.client_count == 0
    finally:
        server.close()


def test_websocket_upgrade_tokens_are_case_insensitive_complete_tokens() -> None:
    server = _server()
    server.start()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((server.host, server.port), timeout=1.0)
        sock.settimeout(1.0)
        sock.sendall(
            _upgrade_request(
                server,
                headers=[
                    ("Connection", "keep-alive, UpGrAdE"),
                    ("Upgrade", "WebSocket"),
                ],
            )
        )
        response = bytearray()
        while b"\r\n\r\n" not in response:
            response.extend(sock.recv(4096))
        assert _http_status(response) == 101
    finally:
        if sock is not None:
            sock.close()
        server.close()


@pytest.mark.parametrize(
    "origin",
    [
        "http://127.0.0.2:9000",
        "https://[0:0:0:0:0:0:0:1]",
    ],
)
def test_websocket_origin_accepts_only_literal_loopback_ranges(origin: str) -> None:
    server = _server()
    server.start()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((server.host, server.port), timeout=1.0)
        sock.settimeout(1.0)
        sock.sendall(
            _upgrade_request(server, headers=[("Origin", origin)])
        )
        response = bytearray()
        while b"\r\n\r\n" not in response:
            response.extend(sock.recv(4096))
        assert _http_status(response) == 101
    finally:
        if sock is not None:
            sock.close()
        server.close()


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost",
        "http://0.0.0.0",
        "http://[::ffff:127.0.0.1]",
        "https://192.168.1.2",
        "http://127.0.0.1:not-a-port",
    ],
)
def test_websocket_origin_rejects_alias_wildcard_and_nonloopback(
    origin: str,
) -> None:
    server = _server()
    server.start()
    try:
        response = _raw_http(
            server,
            _upgrade_request(server, headers=[("Origin", origin)]),
        )
        assert _http_status(response) == 403
    finally:
        server.close()


@pytest.mark.parametrize(
    "frame_header",
    [
        b"\xf1\xff",  # RSV set
        b"\x8b\xff",  # reserved opcode
        b"\x81\x7f",  # unmasked
        b"\x09\xff",  # fragmented control frame
        b"\x89\xff",  # control frame advertising a 64-bit payload
        b"\x81\xff" + struct.pack(">Q", 1 << 40),  # oversized data frame
    ],
)
def test_invalid_huge_frame_headers_close_1002_without_waiting_for_payload(
    frame_header: bytes,
) -> None:
    server = _server()
    server.start()
    try:
        _assert_close_code(server, frame_header, 1002)
    finally:
        server.close()


def test_invalid_text_utf8_closes_with_1007() -> None:
    server = _server()
    server.start()
    try:
        _assert_close_code(server, _masked_frame(0x1, b"\xff"), 1007)
    finally:
        server.close()


def test_invalid_fragmented_text_utf8_closes_with_1007() -> None:
    server = _server()
    server.start()
    sock = _raw_websocket(server)
    try:
        server.wait_for_clients(1, timeout=1.0)
        sock.sendall(_masked_frame(0x1, b"\xf0", fin=False))
        sock.sendall(_masked_frame(0x0, b"\x28"))
        opcode, payload = _recv_server_frame(sock)
        assert opcode == 0x8
        assert struct.unpack(">H", payload[:2])[0] == 1007
    finally:
        sock.close()
        server.close()


def test_invalid_utf8_close_reason_closes_with_1007() -> None:
    server = _server()
    server.start()
    try:
        _assert_close_code(
            server,
            _masked_frame(0x8, struct.pack(">H", 1000) + b"\xff"),
            1007,
        )
    finally:
        server.close()


def test_peer_close_payload_is_echoed_exactly_once() -> None:
    server = _server()
    server.start()
    sock = _raw_websocket(server)
    payload = struct.pack(">H", 1000) + b"done"
    try:
        server.wait_for_clients(1, timeout=1.0)
        sock.sendall(_masked_frame(0x8, payload))
        opcode, echoed = _recv_server_frame(sock)
        assert opcode == 0x8
        assert echoed == payload
        assert sock.recv(1) == b""
    finally:
        sock.close()
        server.close()


def test_protocol_close_frame_is_sent_exactly_once() -> None:
    server = _server()
    server.start()
    sock = _raw_websocket(server)
    try:
        server.wait_for_clients(1, timeout=1.0)
        sock.sendall(b"\x81\x00")
        opcode, payload = _recv_server_frame(sock)
        assert opcode == 0x8
        assert struct.unpack(">H", payload[:2])[0] == 1002
        assert sock.recv(1) == b""
    finally:
        sock.close()
        server.close()


def test_repeated_server_close_sends_1001_and_joins_every_worker() -> None:
    server = _server()
    for _ in range(10):
        server.start()
        sock = _raw_websocket(server)
        server.wait_for_clients(1, timeout=1.0)
        try:
            server.close()
            opcode, payload = _recv_server_frame(sock)
            assert opcode == 0x8
            assert struct.unpack(">H", payload[:2])[0] == 1001
        finally:
            sock.close()
            server.close()
        assert server.client_count == 0
        assert server.active_connection_count == 0
        assert server.worker_thread_count == 0
        assert server._accept_thread is None


def test_maximum_configured_send_queues_stay_well_below_four_gibibytes() -> None:
    config = EgressConfig(
        max_clients=64,
        send_queue_max=2**31 - 1,
        send_queue_max_bytes=8 * 1024 * 1024,
    )

    assert config.max_clients * config.send_queue_max_bytes == 512 * 1024 * 1024


def test_malformed_connection_burst_leaves_no_workers_or_connections() -> None:
    server = _server(max_connections=4)
    server.start()
    try:
        malformed = (
            b"GET / HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Sec-WebSocket-Key: invalid\r\n"
            b"Upgrade: websocket\r\n"
            b"Connection: Upgrade,\r\n\r\n"
        )
        for _ in range(40):
            assert _http_status(_raw_http(server, malformed)) == 400
        _wait_for(
            lambda: (
                server.active_connection_count == 0
                and server.pending_handshake_count == 0
                and server.worker_thread_count == 0
            )
        )
    finally:
        server.close()

    assert server.client_count == 0
    assert server.active_connection_count == 0
    assert server.pending_handshake_count == 0
    assert server.worker_thread_count == 0
    assert server._accept_thread is None
