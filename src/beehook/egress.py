"""Agent-compatible egress: frame assembly and loopback transport (Card 4).

This module wires committed :class:`~beehook.model.DecodedLine` values (and the
optional native :class:`~beehook.geometry.NativeTextGeometry`) to real consumers
while preserving the stable Agent-compatible envelope frozen in
``docs/coordinate-contract.md``.

The envelope, per committed line:

* stable base keys ``{process_path, id, sentence, type: "copyText"}`` — the
  four-field Agent/Textractor consumers already understand,
* one additive top-level ``beehook`` object (``{v, seq, geometry?}``),
* the forced-bypass ``gsm_overlay_coords_v1`` value at top-level
  ``dict_from_ocr`` so GSM-like clients bypass OCR without any GSM change.

Frame assembly (:func:`line_frame`) is pure and I/O-free so it is unit-testable
and shared by every transport. Geometry serialization is best-effort: a failure
appends a diagnostic and still emits the base text line with neither geometry
key, honoring the invariant that a diagnostic never suppresses a text line.

The transport (:class:`EgressServer`) is a dependency-free loopback WebSocket
broadcaster plus a ``GET /status`` endpoint, both bound to a loopback host by
default so there is never an unauthenticated LAN listener.
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from queue import Empty, Full, Queue
from typing import TYPE_CHECKING, Callable
from urllib.parse import urlsplit

from .geometry import NativeTextGeometry
from .gsm_compat import native_geometry_payload, overlay_coords_payload
from .model import DecodedLine, Diagnostic

if TYPE_CHECKING:  # avoid importing the audio subsystem at module load
    from .audio.clip import ClipStore

FRAME_TYPE = "copyText"
BEEHOOK_ENVELOPE_VERSION = 1
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOST = "127.0.0.1"
_DEFAULT_SEND_QUEUE_MAX = 256
_DEFAULT_MAX_CLIENTS = 16
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", ""})


class CoordinateTier(str, Enum):
    """Which coordinate payloads a frame actually carries.

    ``NATIVE_AND_OVERLAY`` — geometry serialized: the frame has both
    ``beehook.geometry`` (native ``gsm_text_geometry_v1``) and top-level
    ``dict_from_ocr`` (``gsm_overlay_coords_v1``).
    ``TEXT_ONLY`` — no geometry was supplied, or it failed to serialize; the
    frame carries the authoritative ``sentence`` and nothing else.
    """

    NATIVE_AND_OVERLAY = "native+overlay"
    TEXT_ONLY = "text-only"


@dataclass(frozen=True, slots=True)
class FrameResult:
    """The assembled JSON-ready frame plus any diagnostics raised assembling it."""

    frame: dict
    tier: CoordinateTier
    diagnostics: tuple[Diagnostic, ...] = field(default_factory=tuple)


def _basename(process_path: str) -> str:
    """Return the executable leaf of a Windows or POSIX path.

    The target is a Windows game, so ``process_path`` is usually a backslash
    path even when beehook runs the core on Linux; split on both separators.
    """
    leaf = process_path
    for separator in ("\\", "/"):
        leaf = leaf.rsplit(separator, 1)[-1]
    return leaf


def line_frame(
    *,
    process_path: str,
    line: DecodedLine,
    geometry: NativeTextGeometry | None = None,
) -> FrameResult:
    """Assemble one Agent-compatible WebSocket frame for a committed line.

    ``geometry`` is optional. When present, both the native and forced-bypass
    payloads are attached; if serializing either raises, a ``geometry-serialize``
    diagnostic is appended and the base text line is emitted unchanged.
    """
    if not isinstance(process_path, str) or not process_path:
        raise ValueError("process_path must be a non-empty str")
    if not isinstance(line, DecodedLine):
        raise TypeError("line must be a DecodedLine")

    frame: dict = {
        "process_path": process_path,
        "id": _basename(process_path),
        "sentence": line.text,
        "type": FRAME_TYPE,
    }
    beehook: dict = {"v": BEEHOOK_ENVELOPE_VERSION, "seq": line.seq}
    frame["beehook"] = beehook

    if geometry is None:
        return FrameResult(frame, CoordinateTier.TEXT_ONLY)

    if isinstance(geometry, NativeTextGeometry) and geometry.sentence != line.text:
        diagnostic = Diagnostic(
            "warn",
            "geometry-mismatch",
            "Coordinate metadata belonged to a different line; sending this line as text only.",
            line.stream.hook_id,
            line.stream.call_site,
        )
        return FrameResult(frame, CoordinateTier.TEXT_ONLY, (diagnostic,))

    try:
        overlay = overlay_coords_payload(geometry)
        native = native_geometry_payload(geometry)
    except Exception as exc:  # noqa: BLE001 - best-effort; never suppress the line
        diagnostic = Diagnostic(
            "warn",
            "geometry-serialize",
            f"geometry could not be serialized; sending text-only line: {type(exc).__name__}",
            line.stream.hook_id,
            line.stream.call_site,
        )
        return FrameResult(frame, CoordinateTier.TEXT_ONLY, (diagnostic,))

    frame["dict_from_ocr"] = overlay
    beehook["geometry"] = native
    return FrameResult(frame, CoordinateTier.NATIVE_AND_OVERLAY)


class EgressStartupError(RuntimeError):
    """The local egress listener could not start."""


@dataclass(frozen=True, slots=True)
class EgressConfig:
    """Loopback transport settings with a bounded queue for every consumer."""

    host: str = _LOOPBACK_HOST
    port: int = 0
    send_queue_max: int = _DEFAULT_SEND_QUEUE_MAX
    max_clients: int = _DEFAULT_MAX_CLIENTS
    clipboard: bool = False

    def __post_init__(self) -> None:
        if self.host in _WILDCARD_HOSTS or self.host not in {"127.0.0.1", "::1"}:
            raise ValueError("egress host must be a loopback address")
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 0 <= self.port <= 65535:
            raise ValueError("egress port must be an integer from 0 through 65535")
        if (
            isinstance(self.send_queue_max, bool)
            or not isinstance(self.send_queue_max, int)
            or self.send_queue_max < 1
        ):
            raise ValueError("send_queue_max must be a positive integer")
        if isinstance(self.max_clients, bool) or not isinstance(self.max_clients, int) or self.max_clients < 1:
            raise ValueError("max_clients must be a positive integer")


@dataclass(frozen=True, slots=True)
class StatusInfo:
    """Non-secret session identity exposed by ``GET /status``."""

    profile_id: str
    session_id: str
    coordinate_tier: CoordinateTier = CoordinateTier.TEXT_ONLY


@dataclass(slots=True, eq=False)
class _Client:
    sock: socket.socket
    queue: Queue[bytes]
    closed: threading.Event = field(default_factory=threading.Event)
    send_lock: threading.Lock = field(default_factory=threading.Lock)
    recv_buffer: bytearray = field(default_factory=bytearray)


def _websocket_frame(payload: bytes, *, opcode: int = 0x1) -> bytes:
    prefix = bytes((0x80 | opcode,))
    length = len(payload)
    if length < 126:
        return prefix + bytes((length,)) + payload
    if length <= 0xFFFF:
        return prefix + b"\x7e" + struct.pack(">H", length) + payload
    return prefix + b"\x7f" + struct.pack(">Q", length) + payload


def _write_clipboard(text: str) -> None:
    """Write Unicode text to the Windows clipboard without an extra dependency."""
    import ctypes
    import sys

    if sys.platform != "win32":
        raise OSError("the system clipboard is only available on Windows")
    global_memory_moveable = 0x0002
    unicode_text = 13
    payload = (text + "\0").encode("utf-16-le")
    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    kernel32.GlobalAlloc.argtypes = (ctypes.c_uint, ctypes.c_size_t)
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = (ctypes.c_void_p,)
    kernel32.GlobalFree.argtypes = (ctypes.c_void_p,)
    user32.OpenClipboard.argtypes = (ctypes.c_void_p,)
    user32.SetClipboardData.argtypes = (ctypes.c_uint, ctypes.c_void_p)
    user32.SetClipboardData.restype = ctypes.c_void_p
    handle = kernel32.GlobalAlloc(global_memory_moveable, len(payload))
    if not handle:
        raise OSError("could not allocate clipboard memory")
    pointer = kernel32.GlobalLock(handle)
    if not pointer:
        kernel32.GlobalFree(handle)
        raise OSError("could not lock clipboard memory")
    try:
        ctypes.memmove(pointer, payload, len(payload))
    finally:
        kernel32.GlobalUnlock(handle)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(handle)
        raise OSError("could not open clipboard")
    try:
        if not user32.EmptyClipboard() or not user32.SetClipboardData(unicode_text, handle):
            kernel32.GlobalFree(handle)
            raise OSError("could not update clipboard")
        handle = None
    finally:
        user32.CloseClipboard()


class EgressServer:
    """Small loopback-only WebSocket broadcaster and HTTP status server."""

    def __init__(
        self,
        config: EgressConfig | None = None,
        *,
        status: StatusInfo,
        clipboard_writer: Callable[[str], None] | None = None,
        clip_store: "ClipStore | None" = None,
    ) -> None:
        self.config = config or EgressConfig()
        self._status = status
        self._clipboard_writer = clipboard_writer
        self._clip_store: "ClipStore | None" = clip_store
        self._listener: socket.socket | None = None
        self._clients: set[_Client] = set()
        self._pending_sockets: set[socket.socket] = set()
        self._threads: set[threading.Thread] = set()
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._broadcast_lock = threading.Lock()
        self._stop = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._last_diagnostic: Diagnostic | None = None
        self._coordinate_tier = status.coordinate_tier
        self._dropped_clients = 0
        self.host = self.config.host
        self.port = self.config.port

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def dropped_clients(self) -> int:
        with self._lock:
            return self._dropped_clients

    @property
    def pending_handshake_count(self) -> int:
        with self._lock:
            return len(self._pending_sockets)

    def start(self) -> None:
        if self._listener is not None:
            return
        self._stop.clear()
        listener = socket.socket(socket.AF_INET6 if self.config.host == "::1" else socket.AF_INET)
        # Socket-reuse semantics diverge by OS, and picking the wrong one is a
        # real bug either way. On POSIX, SO_REUSEADDR only lets a *new* listener
        # rebind a port left in TIME_WAIT by a closed one (needed for a clean
        # restart) and still refuses a second bind to a *live* port. On Windows,
        # SO_REUSEADDR instead behaves like POSIX SO_REUSEPORT: it lets two live
        # sockets share the same port, so a port collision would silently
        # succeed and two servers would fight over one loopback port. Use
        # SO_EXCLUSIVEADDRUSE on Windows so a collision fails closed (raising
        # EgressStartupError), and SO_REUSEADDR elsewhere for fast restarts.
        if sys.platform.startswith("win"):
            _SO_EXCLUSIVEADDRUSE = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
            listener.setsockopt(socket.SOL_SOCKET, _SO_EXCLUSIVEADDRUSE, 1)
        else:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.config.host, self.config.port))
            listener.listen()
            listener.settimeout(0.2)
        except OSError as exc:
            listener.close()
            raise EgressStartupError(
                "The local text-delivery service could not start. "
                "Stop the program already using the configured port, then try again. "
                f"Details: {type(exc).__name__}"
            ) from exc
        self._listener = listener
        self.host = self.config.host
        self.port = listener.getsockname()[1]
        self._accept_thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._accept_thread.start()

    def close(self) -> None:
        self._stop.set()
        listener, self._listener = self._listener, None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        with self._lock:
            clients = tuple(self._clients)
            pending = tuple(self._pending_sockets)
            threads = tuple(self._threads)
            self._pending_sockets.clear()
        for client in clients:
            self._drop_client(client, count=False)
        for conn in pending:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
        current = threading.current_thread()
        for thread in threads:
            if thread is not current:
                thread.join(timeout=2.0)

    def wait_for_clients(self, count: int, *, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while self.client_count != count:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"expected {count} egress clients, found {self.client_count}")
            time.sleep(0.01)

    def broadcast(self, result: FrameResult) -> None:
        if not isinstance(result, FrameResult):
            raise TypeError("result must be a FrameResult")
        with self._broadcast_lock:
            with self._state_lock:
                if result.diagnostics:
                    self._last_diagnostic = result.diagnostics[-1]
                self._coordinate_tier = result.tier
            if self.config.clipboard:
                try:
                    sentence = result.frame["sentence"]
                    if "\0" in sentence:
                        raise ValueError("clipboard text contains an embedded NUL")
                    writer = self._clipboard_writer or _write_clipboard
                    writer(sentence)
                except Exception as exc:  # noqa: BLE001 - optional side effect cannot stop delivery
                    with self._state_lock:
                        self._last_diagnostic = Diagnostic(
                            "warn",
                            "clipboard-write",
                            "The line was delivered, but it could not be copied to the clipboard. "
                            f"Copy it from your consumer instead. Details: {type(exc).__name__}",
                        )
            payload = _websocket_frame(
                json.dumps(result.frame, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            )
            with self._lock:
                clients = tuple(self._clients)
            for client in clients:
                try:
                    client.queue.put(payload, timeout=0.01)
                except Full:
                    self._drop_client(client, count=True)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            listener = self._listener
            if listener is None:
                return
            try:
                conn, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            # Keep the kernel buffer bounded as well as the application queue so
            # a peer that never reads cannot absorb an unbounded burst there.
            conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            conn.settimeout(2.0)
            with self._lock:
                if len(self._pending_sockets) >= self.config.max_clients:
                    conn.close()
                    continue
                self._pending_sockets.add(conn)
            self._spawn(self._serve_connection, conn)

    def _spawn(self, target: Callable[..., None], *args: object) -> None:
        def run() -> None:
            try:
                target(*args)
            finally:
                with self._lock:
                    self._threads.discard(threading.current_thread())

        thread = threading.Thread(target=run, daemon=True)
        with self._lock:
            self._threads.add(thread)
        thread.start()

    def _serve_connection(self, conn: socket.socket) -> None:
        client: _Client | None = None
        try:
            request, remainder = self._read_headers(conn)
            request_line, headers = self._parse_request(request)
            parts = request_line.split(" ")
            path = parts[1] if len(parts) == 3 else ""
            if path == "/status" and headers.get("upgrade", "").lower() != "websocket":
                self._untrack_pending(conn)
                self._send_http(conn, 200, self._status_body())
                return
            if path.startswith("/clip/") and headers.get("upgrade", "").lower() != "websocket":
                self._untrack_pending(conn)
                self._serve_clip(conn, path)
                return
            if path != "/" or headers.get("upgrade", "").lower() != "websocket":
                self._untrack_pending(conn)
                self._send_http(conn, 404, {"error": "not found"})
                return
            key = headers.get("sec-websocket-key")
            if not self._valid_upgrade(parts, headers, key):
                self._untrack_pending(conn)
                self._send_http(conn, 400, {"error": "missing WebSocket key"})
                return
            origin = headers.get("origin")
            if origin is not None and not self._loopback_origin(origin):
                self._untrack_pending(conn)
                self._send_http(conn, 403, {"error": "cross-site WebSocket origin rejected"})
                return
            assert key is not None
            accept = base64.b64encode(
                hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
            ).decode("ascii")
            client = _Client(conn, Queue(maxsize=self.config.send_queue_max))
            client.recv_buffer.extend(remainder)
            with self._lock:
                at_capacity = len(self._clients) >= self.config.max_clients
                if not at_capacity:
                    self._clients.add(client)
                self._pending_sockets.discard(conn)
            if at_capacity:
                self._send_http(
                    conn,
                    503,
                    {"error": "consumer limit reached", "action": "Close another consumer and try again."},
                )
                return
            conn.sendall(
                ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                 "Connection: Upgrade\r\n" f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode("ascii")
            )
            self._spawn(self._writer_loop, client)
            self._monitor_client(client)
        except (ConnectionError, OSError, ValueError):
            if client is not None:
                self._drop_client(client, count=False)
            else:
                self._untrack_pending(conn)
                try:
                    conn.close()
                except OSError:
                    pass

    def _untrack_pending(self, conn: socket.socket) -> None:
        with self._lock:
            self._pending_sockets.discard(conn)

    def _serve_clip(self, conn: socket.socket, path: str) -> None:
        """Serve ``GET /clip/{seq}`` per the frozen 200/202/404 contract.

        ``seq`` is parsed as a plain integer looked up in the in-memory store;
        no filesystem path is ever joined from request input (plan Part 8). A
        non-integer or absent store answers ``404`` without distinction.
        """
        raw_seq = path[len("/clip/") :]
        store = self._clip_store
        if store is None or not raw_seq.isdigit():
            self._send_http_bytes(conn, 404, b"", None)
            return
        result = store.serve(int(raw_seq))
        self._send_http_bytes(conn, result.status, result.body or b"", result.content_type)

    @staticmethod
    def _valid_upgrade(parts: list[str], headers: dict[str, str], key: str | None) -> bool:
        if parts[0] != "GET" or parts[2] != "HTTP/1.1":
            return False
        connection_tokens = {item.strip().lower() for item in headers.get("connection", "").split(",")}
        if "upgrade" not in connection_tokens or headers.get("sec-websocket-version") != "13":
            return False
        if key is None:
            return False
        try:
            return len(base64.b64decode(key, validate=True)) == 16
        except (ValueError, TypeError):
            return False

    @staticmethod
    def _loopback_origin(origin: str) -> bool:
        parsed = urlsplit(origin)
        return parsed.scheme in {"http", "https"} and parsed.hostname in {"127.0.0.1", "::1"}

    @staticmethod
    def _read_headers(conn: socket.socket) -> tuple[bytes, bytes]:
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = conn.recv(4096)
            if not chunk or len(data) + len(chunk) > 16384:
                raise ConnectionError("incomplete or oversized HTTP request")
            data += chunk
        header, remainder = data.split(b"\r\n\r\n", 1)
        return header, remainder

    @staticmethod
    def _parse_request(raw: bytes) -> tuple[str, dict[str, str]]:
        lines = raw.decode("latin-1").split("\r\n")
        headers = {}
        for line in lines[1:]:
            name, separator, value = line.partition(":")
            if separator:
                headers[name.strip().lower()] = value.strip()
        return lines[0], headers

    def _writer_loop(self, client: _Client) -> None:
        while not client.closed.is_set():
            try:
                payload = client.queue.get(timeout=0.1)
                with client.send_lock:
                    client.sock.sendall(payload)
            except Empty:
                continue
            except OSError:
                self._drop_client(client, count=False)
                return

    def _monitor_client(self, client: _Client) -> None:
        client.sock.settimeout(0.2)
        fragmented = False
        fragmented_opcode = 0
        fragmented_payload = bytearray()
        while not self._stop.is_set() and not client.closed.is_set():
            try:
                fin, opcode, payload = self._recv_client_frame(client)
                if opcode == 0x8:
                    if not self._valid_close_payload(payload):
                        raise ValueError("invalid close payload")
                    with client.send_lock:
                        client.sock.sendall(_websocket_frame(payload[:125], opcode=0x8))
                    break
                if opcode == 0x9:
                    with client.send_lock:
                        client.sock.sendall(_websocket_frame(payload, opcode=0xA))
                elif opcode == 0x0:
                    if not fragmented:
                        raise ValueError("unexpected continuation frame")
                    fragmented_payload.extend(payload)
                    if len(fragmented_payload) > 1 << 20:
                        raise ValueError("fragmented message is too large")
                    if fin and fragmented_opcode == 0x1:
                        fragmented_payload.decode("utf-8")
                    fragmented = not fin
                elif opcode in {0x1, 0x2}:
                    if fragmented:
                        raise ValueError("new data frame during fragmented message")
                    fragmented = not fin
                    if fin and opcode == 0x1:
                        payload.decode("utf-8")
                    elif not fin:
                        fragmented_opcode = opcode
                        fragmented_payload = bytearray(payload)
            except socket.timeout:
                continue
            except (ConnectionError, OSError, ValueError):
                break
        self._drop_client(client, count=False)

    def _recv_client_frame(self, client: _Client) -> tuple[bool, int, bytes]:
        header = self._recv_exact(client, 2)
        first, second = header
        fin = bool(first & 0x80)
        if first & 0x70:
            raise ValueError("reserved WebSocket bits are not supported")
        opcode = first & 0x0F
        if opcode not in {0x0, 0x1, 0x2, 0x8, 0x9, 0xA} or not second & 0x80:
            raise ValueError("invalid or unmasked client frame")
        length = second & 0x7F
        if length == 126:
            (length,) = struct.unpack(">H", self._recv_exact(client, 2))
        elif length == 127:
            (length,) = struct.unpack(">Q", self._recv_exact(client, 8))
        if length > 1 << 20 or (opcode >= 0x8 and (not fin or length > 125)):
            raise ValueError("oversized or fragmented control frame")
        mask = self._recv_exact(client, 4)
        payload = self._recv_exact(client, length)
        return fin, opcode, bytes(value ^ mask[index % 4] for index, value in enumerate(payload))

    def _recv_exact(self, client: _Client, length: int) -> bytes:
        data = bytearray()
        if client.recv_buffer:
            take = min(length, len(client.recv_buffer))
            data.extend(client.recv_buffer[:take])
            del client.recv_buffer[:take]
        while len(data) < length:
            try:
                chunk = client.sock.recv(length - len(data))
            except socket.timeout:
                if self._stop.is_set() or client.closed.is_set():
                    raise ConnectionError("server stopping")
                continue
            if not chunk:
                raise ConnectionError("client disconnected")
            data.extend(chunk)
        return bytes(data)

    @staticmethod
    def _valid_close_payload(payload: bytes) -> bool:
        if len(payload) == 1:
            return False
        if len(payload) >= 2:
            (code,) = struct.unpack(">H", payload[:2])
            if not (code in range(1000, 1015) and code not in {1004, 1005, 1006}) and not (
                3000 <= code <= 4999
            ):
                return False
            try:
                payload[2:].decode("utf-8")
            except UnicodeDecodeError:
                return False
        return True

    def _drop_client(self, client: _Client, *, count: bool) -> None:
        with self._lock:
            existed = client in self._clients
            self._clients.discard(client)
            if existed and count:
                self._dropped_clients += 1
        if not client.closed.is_set():
            client.closed.set()
            try:
                client.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            client.sock.close()

    def _status_body(self) -> dict:
        with self._state_lock:
            tier = self._coordinate_tier
            diagnostic = self._last_diagnostic
        body: dict = {
            "status": "ok",
            "profile": self._status.profile_id,
            "session": self._status.session_id,
            "coordinate_tier": tier.value,
        }
        if diagnostic is not None:
            body["last_diagnostic"] = {
                "level": diagnostic.level,
                "code": diagnostic.code,
                "message": diagnostic.message,
            }
        return body

    @staticmethod
    def _send_http(conn: socket.socket, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        reason = {
            200: "OK",
            400: "Bad Request",
            403: "Forbidden",
            404: "Not Found",
            503: "Service Unavailable",
        }[status]
        conn.sendall(
            f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + payload
        )
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        conn.close()

    @staticmethod
    def _send_http_bytes(
        conn: socket.socket, status: int, body: bytes, content_type: str | None
    ) -> None:
        """Send a raw (possibly binary) HTTP body — the audio clip route.

        202 and 404 carry an empty body; 200 carries the clip bytes with its
        declared ``Content-Type``.
        """
        reason = {200: "OK", 202: "Accepted", 404: "Not Found"}.get(status, "Not Found")
        headers = f"HTTP/1.1 {status} {reason}\r\n"
        if content_type is not None:
            headers += f"Content-Type: {content_type}\r\n"
        headers += f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n"
        try:
            conn.sendall(headers.encode("ascii") + body)
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        conn.close()
