"""A dependency-free WebSocket + HTTP status client for egress tests.

This is a *pinned consumer fixture*, not production code and not copied from any
GPL implementation. It speaks just enough of RFC 6455 (client handshake, read a
server text frame, send a close) to receive one beehook egress frame, and it
speaks plain HTTP/1.1 for ``GET /status``. Tests use it to stand in for a
GSM-style consumer and for an Agent-style four-field consumer.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
from dataclasses import dataclass
from typing import Any

from tests.contract import validate_overlay_coords

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class FakeConsumer:
    """A minimal loopback WebSocket client that reads server text frames."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        timeout: float = 5.0,
        origin: str | None = None,
    ) -> None:
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        self._buffer = b""
        self._key = base64.b64encode(os.urandom(16)).decode("ascii")
        self._handshake(host, port, origin)

    def _handshake(self, host: str, port: int, origin: str | None) -> None:
        origin_header = f"Origin: {origin}\r\n" if origin is not None else ""
        request = (
            f"GET / HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {self._key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"{origin_header}"
            f"\r\n"
        )
        self._sock.sendall(request.encode("ascii"))
        header = self._read_until(b"\r\n\r\n")
        text = header.decode("latin-1")
        status_line = text.split("\r\n", 1)[0]
        if "101" not in status_line:
            raise AssertionError(f"handshake failed: {status_line!r}")
        expected = base64.b64encode(
            hashlib.sha1((self._key + _GUID).encode("ascii")).digest()
        ).decode("ascii")
        assert f"sec-websocket-accept: {expected}".lower() in text.lower(), text

    def _read_until(self, marker: bytes) -> bytes:
        while marker not in self._buffer:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed during handshake")
            self._buffer += chunk
        head, self._buffer = self._buffer.split(marker, 1)
        return head + marker

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buffer) < n:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("connection closed while reading frame")
            self._buffer += chunk
        head, self._buffer = self._buffer[:n], self._buffer[n:]
        return head

    def recv_text(self) -> str:
        """Read one unmasked server text frame (opcode 0x1). Fragmentation-free."""
        first, second = self._recv_exact(2)
        opcode = first & 0x0F
        if opcode == 0x8:  # close
            raise ConnectionError("server sent close frame")
        assert opcode == 0x1, f"expected text frame, got opcode {opcode:#x}"
        length = second & 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", self._recv_exact(2))
        elif length == 127:
            (length,) = struct.unpack(">Q", self._recv_exact(8))
        payload = self._recv_exact(length)
        return payload.decode("utf-8")

    def recv_json(self) -> dict[str, Any]:
        return json.loads(self.recv_text())

    def send_frame(self, opcode: int, payload: bytes, *, fin: bool = True) -> None:
        """Send one masked client frame, including intentionally malformed payloads."""
        mask = os.urandom(4)
        length = len(payload)
        header = bytes(((0x80 if fin else 0) | opcode,))
        if length < 126:
            header += bytes((0x80 | length,))
        elif length <= 0xFFFF:
            header += b"\xfe" + struct.pack(">H", length)
        else:
            header += b"\xff" + struct.pack(">Q", length)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._sock.sendall(header + mask + masked)

    def close(self) -> None:
        try:
            # client close frame, masked per RFC 6455
            mask = os.urandom(4)
            self._sock.sendall(b"\x88\x80" + mask)
        except OSError:
            pass
        finally:
            self._sock.close()

    def __enter__(self) -> "FakeConsumer":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


@dataclass(frozen=True, slots=True)
class GsmLine:
    """The fields consumed by GSM's generic WebSocket intake path."""

    sentence: str
    coordinates: dict[str, Any] | None

    @property
    def has_trusted_coordinates(self) -> bool:
        return self.coordinates is not None


class FakeGsmConsumer(FakeConsumer):
    """Independent GSM-like consumer that validates forced-bypass metadata."""

    def recv_line(self) -> GsmLine:
        frame = self.recv_json()
        sentence = frame["sentence"]
        if not isinstance(sentence, str):
            raise ValueError("sentence must be a string")
        coordinates = frame.get("dict_from_ocr")
        if coordinates is not None:
            validate_overlay_coords(coordinates)
        return GsmLine(sentence=sentence, coordinates=coordinates)


def http_get(host: str, port: int, path: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Issue a plain HTTP/1.1 GET and return (status_code, parsed-json-body)."""
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    try:
        request = f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
        sock.sendall(request.encode("ascii"))
        raw = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
    finally:
        sock.close()
    header, _, body = raw.partition(b"\r\n\r\n")
    status_line = header.split(b"\r\n", 1)[0].decode("latin-1")
    status_code = int(status_line.split(" ", 2)[1])
    parsed = json.loads(body.decode("utf-8")) if body.strip() else {}
    return {"status": status_code, "body": parsed}


def http_get_raw(host: str, port: int, path: str, *, timeout: float = 5.0) -> dict[str, Any]:
    """Issue a plain HTTP/1.1 GET and return status + raw body bytes + content-type.

    Used for ``GET /clip/{seq}`` where the body is audio, not JSON.
    """
    sock = socket.create_connection((host, port), timeout=timeout)
    sock.settimeout(timeout)
    try:
        request = f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
        sock.sendall(request.encode("ascii"))
        raw = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            raw += chunk
    finally:
        sock.close()
    header, _, body = raw.partition(b"\r\n\r\n")
    lines = header.split(b"\r\n")
    status_code = int(lines[0].split(b" ", 2)[1])
    content_type = None
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep and name.strip().lower() == b"content-type":
            content_type = value.strip().decode("latin-1")
    return {"status": status_code, "body": body, "content_type": content_type}
