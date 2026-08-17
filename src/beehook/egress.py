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
import ipaddress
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
    from .audio.clip import ClipHttpStream, ClipStore

FRAME_TYPE = "copyText"
BEEHOOK_ENVELOPE_VERSION = 1
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_LOOPBACK_HOST = "127.0.0.1"
_DEFAULT_SEND_QUEUE_MAX = 256
_DEFAULT_SEND_QUEUE_MAX_BYTES = 8 * 1024 * 1024
_DEFAULT_MAX_CLIENTS = 16
_DEFAULT_MAX_CONNECTIONS = 32
_DEFAULT_MAX_CLIP_READS = 2
_MAX_CONNECTIONS = 64
_MAX_CLIP_READS = 4
MAX_WEBSOCKET_MESSAGE_BYTES = 1_048_576
_MAX_WEBSOCKET_FRAME_BYTES = MAX_WEBSOCKET_MESSAGE_BYTES + 10
_MAX_SEND_QUEUE_BYTES = 8 * 1024 * 1024
_CLIP_SEND_CHUNK_BYTES = 64 * 1024
_CLOSE_TIMEOUT_SECONDS = 3.0
_CLOSE_FRAME_LOCK_TIMEOUT_SECONDS = 0.25
_HTTP_TOKEN_CHARACTERS = frozenset(
    "!#$%&'*+-.^_`|~"
    "0123456789"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
)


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


class FrameTooLarge(ValueError):
    """A text frame cannot fit GSM's pinned WebSocket message ceiling."""


class WebSocketProtocolError(ValueError):
    """A peer frame violated RFC 6455 and requires a protocol close."""

    def __init__(self, message: str, *, close_code: int = 1002) -> None:
        super().__init__(message)
        self.close_code = close_code


def _loopback_address(host: object) -> tuple[str, socket.AddressFamily]:
    """Classify one literal loopback address without consulting DNS."""
    if not isinstance(host, str):
        raise ValueError("egress host must be a loopback IP literal")
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("egress host must be a loopback IP literal") from exc
    if isinstance(address, ipaddress.IPv4Address):
        if not address.is_loopback:
            raise ValueError("egress host must be a loopback IP literal")
        return str(address), socket.AF_INET
    if address != ipaddress.IPv6Address("::1"):
        raise ValueError("egress host must be a loopback IP literal")
    return str(address), socket.AF_INET6


def _is_http_token(value: str) -> bool:
    return bool(value) and all(character in _HTTP_TOKEN_CHARACTERS for character in value)


def _http_tokens(value: str) -> tuple[str, ...]:
    """Parse a comma-separated HTTP token field, rejecting empty/partial tokens."""
    tokens = tuple(item.strip() for item in value.split(","))
    if not tokens or any(not _is_http_token(item) for item in tokens):
        raise ValueError("malformed HTTP token list")
    return tuple(item.lower() for item in tokens)


def _json_string_size(text: str) -> int:
    """Return compact-JSON UTF-8 bytes for one string without materializing it."""
    size = 2  # surrounding quotes
    for character in text:
        codepoint = ord(character)
        if character in {'"', "\\"}:
            size += 2
        elif codepoint <= 0x1F:
            size += 2 if character in "\b\f\n\r\t" else 6
        elif codepoint <= 0x7F:
            size += 1
        elif codepoint <= 0x7FF:
            size += 2
        elif 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("frame strings must not contain unpaired surrogates")
        elif codepoint <= 0xFFFF:
            size += 3
        else:
            size += 4
        if size > MAX_WEBSOCKET_MESSAGE_BYTES:
            raise FrameTooLarge(
                "WebSocket message exceeds the 1,048,576-byte GSM ceiling"
            )
    return size


def _check_frame_strings(value: object, ancestors: set[int] | None = None) -> None:
    """Bound every JSON string before JSONEncoder can create an escaped copy."""
    if isinstance(value, str):
        _json_string_size(value)
        return
    if not isinstance(value, (dict, list, tuple)):
        return
    ancestors = ancestors if ancestors is not None else set()
    identity = id(value)
    if identity in ancestors:
        raise ValueError("frame must not contain circular references")
    ancestors.add(identity)
    try:
        if isinstance(value, dict):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise TypeError("frame object keys must be strings")
                _json_string_size(key)
                _check_frame_strings(item, ancestors)
        else:
            for item in value:
                _check_frame_strings(item, ancestors)
    finally:
        ancestors.remove(identity)


def _json_payload_bounded(frame: dict) -> bytes:
    """Encode compact JSON while retaining no more than one GSM message."""
    _check_frame_strings(frame)
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
    payload = bytearray()
    for chunk in encoder.iterencode(frame):
        encoded = chunk.encode("utf-8")
        if len(payload) + len(encoded) > MAX_WEBSOCKET_MESSAGE_BYTES:
            raise FrameTooLarge(
                "WebSocket message exceeds the 1,048,576-byte GSM ceiling"
            )
        payload.extend(encoded)
    return bytes(payload)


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
    _json_payload_bounded(frame)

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
    try:
        _json_payload_bounded(frame)
    except FrameTooLarge:
        del frame["dict_from_ocr"]
        del beehook["geometry"]
        diagnostic = Diagnostic(
            "warn",
            "geometry-frame-too-large",
            "Coordinate metadata exceeded the consumer message limit; sending this line as text only.",
            line.stream.hook_id,
            line.stream.call_site,
        )
        return FrameResult(frame, CoordinateTier.TEXT_ONLY, (diagnostic,))
    except Exception as exc:  # noqa: BLE001 - encoding geometry remains additive
        del frame["dict_from_ocr"]
        del beehook["geometry"]
        diagnostic = Diagnostic(
            "warn",
            "geometry-serialize",
            f"geometry could not be serialized; sending text-only line: {type(exc).__name__}",
            line.stream.hook_id,
            line.stream.call_site,
        )
        return FrameResult(frame, CoordinateTier.TEXT_ONLY, (diagnostic,))
    return FrameResult(frame, CoordinateTier.NATIVE_AND_OVERLAY)


class EgressStartupError(RuntimeError):
    """The local egress listener could not start."""


@dataclass(frozen=True, slots=True)
class EgressConfig:
    """Loopback transport settings with a bounded queue for every consumer."""

    host: str = _LOOPBACK_HOST
    port: int = 0
    send_queue_max: int = _DEFAULT_SEND_QUEUE_MAX
    send_queue_max_bytes: int = _DEFAULT_SEND_QUEUE_MAX_BYTES
    max_clients: int = _DEFAULT_MAX_CLIENTS
    max_connections: int = _DEFAULT_MAX_CONNECTIONS
    max_clip_reads: int = _DEFAULT_MAX_CLIP_READS
    clipboard: bool = False

    def __post_init__(self) -> None:
        host, _ = _loopback_address(self.host)
        object.__setattr__(self, "host", host)
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not 0 <= self.port <= 65535:
            raise ValueError("egress port must be an integer from 0 through 65535")
        if (
            isinstance(self.send_queue_max, bool)
            or not isinstance(self.send_queue_max, int)
            or self.send_queue_max < 1
        ):
            raise ValueError("send_queue_max must be a positive integer")
        if (
            isinstance(self.send_queue_max_bytes, bool)
            or not isinstance(self.send_queue_max_bytes, int)
            or not _MAX_WEBSOCKET_FRAME_BYTES
            <= self.send_queue_max_bytes
            <= _MAX_SEND_QUEUE_BYTES
        ):
            raise ValueError(
                "send_queue_max_bytes must fit one maximum WebSocket frame "
                f"and be no greater than {_MAX_SEND_QUEUE_BYTES}"
            )
        if (
            isinstance(self.max_clients, bool)
            or not isinstance(self.max_clients, int)
            or not 1 <= self.max_clients <= _MAX_CONNECTIONS
        ):
            raise ValueError(
                f"max_clients must be an integer from 1 through {_MAX_CONNECTIONS}"
            )
        if (
            isinstance(self.max_connections, bool)
            or not isinstance(self.max_connections, int)
            or not 1 <= self.max_connections <= _MAX_CONNECTIONS
        ):
            raise ValueError(
                f"max_connections must be an integer from 1 through {_MAX_CONNECTIONS}"
            )
        if (
            isinstance(self.max_clip_reads, bool)
            or not isinstance(self.max_clip_reads, int)
            or not 1 <= self.max_clip_reads <= _MAX_CLIP_READS
        ):
            raise ValueError(
                f"max_clip_reads must be an integer from 1 through {_MAX_CLIP_READS}"
            )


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
    queue_lock: threading.Lock = field(default_factory=threading.Lock)
    close_lock: threading.Lock = field(default_factory=threading.Lock)
    close_sent: threading.Event = field(default_factory=threading.Event)
    queued_bytes: int = 0
    recv_buffer: bytearray = field(default_factory=bytearray)


def _websocket_frame(payload: bytes, *, opcode: int = 0x1) -> bytes:
    if len(payload) > MAX_WEBSOCKET_MESSAGE_BYTES:
        raise FrameTooLarge(
            "WebSocket message exceeds the 1,048,576-byte GSM ceiling"
        )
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
        self._connections: set[socket.socket] = set()
        self._pending_sockets: set[socket.socket] = set()
        self._threads: set[threading.Thread] = set()
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.RLock()
        self._state_lock = threading.Lock()
        self._broadcast_lock = threading.Lock()
        self._clip_read_slots = threading.BoundedSemaphore(self.config.max_clip_reads)
        self._stop = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._last_diagnostic: Diagnostic | None = None
        self._coordinate_tier = status.coordinate_tier
        self._dropped_clients = 0
        self._dropped_frames = 0
        self._send_queue_drop_warnings = 0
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
    def dropped_frames(self) -> int:
        with self._lock:
            return self._dropped_frames

    @property
    def send_queue_drop_warnings(self) -> int:
        with self._lock:
            return self._send_queue_drop_warnings

    @property
    def pending_handshake_count(self) -> int:
        with self._lock:
            return len(self._pending_sockets)

    @property
    def active_connection_count(self) -> int:
        with self._lock:
            return len(self._connections)

    @property
    def worker_thread_count(self) -> int:
        with self._lock:
            return len(self._threads)

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._listener is not None:
                return
            self._stop.clear()
            listener: socket.socket | None = None
            accept_thread: threading.Thread | None = None
            try:
                _, family = _loopback_address(self.config.host)
                listener = socket.socket(family)
                # POSIX SO_REUSEADDR permits fast restart but not a second live
                # bind. Windows needs SO_EXCLUSIVEADDRUSE for that same result.
                if sys.platform.startswith("win"):
                    exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", -5)
                    listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
                else:
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind((self.config.host, self.config.port))
                listener.listen(self.config.max_connections)
                listener.settimeout(0.2)

                # Publish the shared HTTP/WebSocket listener only for the short
                # interval needed by the accept loop. Any later startup failure
                # is rolled back below before start() returns to its caller.
                self._listener = listener
                self.host = self.config.host
                self.port = listener.getsockname()[1]
                accept_thread = threading.Thread(
                    target=self._accept_loop,
                    name="beehook-egress-accept",
                    daemon=True,
                )
                self._accept_thread = accept_thread
                accept_thread.start()
            except Exception as exc:
                self._stop.set()
                if self._listener is listener:
                    self._listener = None
                if listener is not None:
                    try:
                        listener.close()
                    except OSError:
                        pass
                self._shutdown_runtime(
                    deadline=time.monotonic() + _CLOSE_TIMEOUT_SECONDS
                )
                self.host = self.config.host
                self.port = self.config.port
                raise EgressStartupError(
                    "The local text-delivery service could not start. "
                    "Stop the program already using the configured port, then try again. "
                    f"Details: {type(exc).__name__}"
                ) from exc

    def close(self) -> None:
        with self._lifecycle_lock:
            self._stop.set()
            listener, self._listener = self._listener, None
            if listener is not None:
                try:
                    listener.close()
                except OSError:
                    pass
            self._shutdown_runtime(
                deadline=time.monotonic() + _CLOSE_TIMEOUT_SECONDS
            )

    def _shutdown_runtime(self, *, deadline: float) -> None:
        with self._lock:
            clients = tuple(self._clients)
            connections = tuple(self._connections)
            self._pending_sockets.clear()
        for client in clients:
            self._drop_client(
                client,
                count=False,
                close_code=1001,
            )
        for conn in connections:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                conn.close()
            except OSError:
                pass
        accept_thread = self._accept_thread
        if accept_thread is not None and accept_thread is not threading.current_thread():
            if accept_thread.ident is not None:
                accept_thread.join(
                    timeout=max(0.0, deadline - time.monotonic())
                )
        if accept_thread is None or not accept_thread.is_alive():
            self._accept_thread = None
        current = threading.current_thread()
        while time.monotonic() < deadline:
            with self._lock:
                threads = tuple(
                    thread
                    for thread in self._threads
                    if thread is not current and thread.is_alive()
                )
            if not threads:
                break
            for thread in threads:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                thread.join(timeout=remaining)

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
            payload = _websocket_frame(_json_payload_bounded(result.frame))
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
            with self._lock:
                clients = tuple(self._clients)
            for client in clients:
                dropped = self._enqueue_client(client, payload)
                if dropped:
                    with self._lock:
                        self._dropped_frames += dropped
                        self._send_queue_drop_warnings += 1
                    with self._state_lock:
                        self._last_diagnostic = Diagnostic(
                            "warn",
                            "send-queue-overflow",
                            "A slow consumer lost its oldest queued line; delivery continued.",
                        )

    def _enqueue_client(self, client: _Client, payload: bytes) -> int:
        """Queue one complete line without waiting, dropping oldest first."""
        if client.closed.is_set():
            return 0
        dropped = 0
        with client.queue_lock:
            if client.closed.is_set():
                return 0
            while (
                client.queue.qsize() >= self.config.send_queue_max
                or client.queued_bytes + len(payload)
                > self.config.send_queue_max_bytes
            ):
                try:
                    oldest = client.queue.get_nowait()
                except Empty:
                    client.queued_bytes = 0
                    break
                client.queued_bytes = max(
                    0,
                    client.queued_bytes - len(oldest),
                )
                dropped += 1
            try:
                client.queue.put_nowait(payload)
            except Full:
                # The queue is mutated only while queue_lock is held. Treat an
                # unexpected implementation-level Full as a dropped new frame.
                return dropped + 1
            client.queued_bytes += len(payload)
        return dropped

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
            try:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
                conn.settimeout(2.0)
            except OSError:
                conn.close()
                continue
            with self._lock:
                if (
                    self._stop.is_set()
                    or listener is not self._listener
                    or len(self._connections) >= self.config.max_connections
                ):
                    conn.close()
                    continue
                self._connections.add(conn)
                self._pending_sockets.add(conn)
            worker = self._spawn(
                self._serve_connection,
                conn,
                connection=conn,
            )
            if worker is None:
                with self._lock:
                    self._connections.discard(conn)
                    self._pending_sockets.discard(conn)
                try:
                    conn.close()
                except OSError:
                    pass
                if self._stop.is_set():
                    return

    def _spawn(
        self,
        target: Callable[..., None],
        *args: object,
        connection: socket.socket | None = None,
    ) -> threading.Thread | None:
        def run() -> None:
            try:
                target(*args)
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except OSError:
                        pass
                with self._lock:
                    self._threads.discard(threading.current_thread())
                    if connection is not None:
                        self._connections.discard(connection)
                        self._pending_sockets.discard(connection)

        thread = threading.Thread(
            target=run,
            name=f"beehook-egress-{getattr(target, '__name__', 'worker')}",
            daemon=True,
        )
        with self._lock:
            if self._stop.is_set():
                return None
            self._threads.add(thread)
            try:
                thread.start()
            except Exception:
                if thread.ident is None:
                    self._threads.discard(thread)
                    return None
        return thread

    def _serve_connection(self, conn: socket.socket) -> None:
        client: _Client | None = None
        try:
            request, remainder = self._read_headers(conn)
            try:
                request_line, headers = self._parse_request(request)
            except ValueError:
                self._untrack_pending(conn)
                self._send_http(conn, 400, {"error": "malformed request"})
                return
            parts = request_line.split(" ")
            method, path, version = parts
            if method != "GET":
                self._untrack_pending(conn)
                if remainder:
                    self._send_http(conn, 400, {"error": "request body not allowed"})
                else:
                    self._send_http(conn, 405, {"error": "method not allowed"})
                return

            connection_tokens = (
                _http_tokens(headers["connection"])
                if "connection" in headers
                else ()
            )
            upgrade_attempt = (
                "upgrade" in connection_tokens
                or any(
                    name in headers
                    for name in (
                        "upgrade",
                        "sec-websocket-key",
                        "sec-websocket-version",
                    )
                )
            )
            if upgrade_attempt:
                key = headers.get("sec-websocket-key")
                if path != "/" or not self._valid_upgrade(parts, headers, key):
                    self._untrack_pending(conn)
                    self._send_http(conn, 400, {"error": "invalid WebSocket upgrade"})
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
                writer = self._spawn(self._writer_loop, client)
                if writer is None:
                    self._drop_client(client, count=False, close_code=1001)
                    return
                self._monitor_client(client)
                # Keep this connection's global slot until both of its worker
                # threads are gone.
                while writer.is_alive():
                    writer.join(timeout=0.1)
                    if self._stop.is_set() and client.closed.is_set():
                        break
                return

            if remainder:
                self._untrack_pending(conn)
                self._send_http(conn, 400, {"error": "request body not allowed"})
                return
            if path == "/status":
                self._untrack_pending(conn)
                self._send_http(conn, 200, self._status_body())
                return
            if path.startswith("/clip/"):
                self._untrack_pending(conn)
                self._serve_clip(conn, path)
                return
            self._untrack_pending(conn)
            self._send_http(conn, 404, {"error": "not found"})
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
        non-integer or absent store answers ``404`` without distinction. Only
        a clip confirmed ready competes for a read slot, so ``503`` means a
        genuinely ready clip could not be admitted without blocking.
        """
        raw_seq = path[len("/clip/") :]
        store = self._clip_store
        if store is None or not raw_seq.isdigit():
            self._send_http_bytes(conn, 404, b"", None)
            return
        seq = int(raw_seq)
        try:
            state = store.state(seq)
        except Exception:  # noqa: BLE001 - clip metadata remains optional
            self._send_http_bytes(conn, 404, b"", None)
            return
        state_value = getattr(state, "value", state)
        if state_value == "pending":
            self._send_http_bytes(conn, 202, b"", None)
            return
        if state_value != "ready":
            self._send_http_bytes(conn, 404, b"", None)
            return
        if not self._clip_read_slots.acquire(blocking=False):
            self._send_http_bytes(conn, 503, b"", None)
            return
        try:
            try:
                stream = store.open_for_http(seq)
            except Exception:  # noqa: BLE001 - clip I/O remains optional
                self._send_http_bytes(conn, 404, b"", None)
                return
            try:
                self._send_http_stream(conn, stream)
            finally:
                stream.close()
        except Exception:  # noqa: BLE001 - clip I/O can never escape into text egress
            return
        finally:
            self._clip_read_slots.release()

    @staticmethod
    def _valid_upgrade(parts: list[str], headers: dict[str, str], key: str | None) -> bool:
        if parts[0] != "GET" or parts[2] != "HTTP/1.1":
            return False
        try:
            connection_tokens = _http_tokens(headers.get("connection", ""))
            upgrade_tokens = _http_tokens(headers.get("upgrade", ""))
        except ValueError:
            return False
        if (
            "upgrade" not in connection_tokens
            or upgrade_tokens != ("websocket",)
            or headers.get("sec-websocket-version") != "13"
        ):
            return False
        if key is None:
            return False
        try:
            decoded = base64.b64decode(key.encode("ascii"), validate=True)
        except (UnicodeEncodeError, ValueError, TypeError):
            return False
        return (
            len(decoded) == 16
            and base64.b64encode(decoded).decode("ascii") == key
        )

    @staticmethod
    def _loopback_origin(origin: str) -> bool:
        try:
            parsed = urlsplit(origin)
            if (
                parsed.scheme not in {"http", "https"}
                or parsed.hostname is None
                or parsed.username is not None
                or parsed.password is not None
                or parsed.path not in {"", "/"}
                or parsed.query
                or parsed.fragment
            ):
                return False
            _ = parsed.port
            _loopback_address(parsed.hostname)
        except ValueError:
            return False
        return True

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
        if not lines or lines[0].count(" ") != 2:
            raise ValueError("malformed request line")
        method, path, version = lines[0].split(" ")
        if (
            not _is_http_token(method)
            or not path.startswith("/")
            or any(ord(character) < 0x20 or ord(character) == 0x7F for character in path)
            or version != "HTTP/1.1"
        ):
            raise ValueError("malformed request line")

        headers: dict[str, str] = {}
        for line in lines[1:]:
            if not line or line[0] in " \t":
                raise ValueError("empty or folded header")
            name, separator, value = line.partition(":")
            if (
                not separator
                or name != name.strip()
                or not _is_http_token(name)
            ):
                raise ValueError("malformed header")
            lowered = name.lower()
            if lowered in headers:
                raise ValueError("duplicate header")
            value = value.strip(" \t")
            if any(
                (ord(character) < 0x20 and character != "\t")
                or ord(character) == 0x7F
                for character in value
            ):
                raise ValueError("malformed header value")
            headers[lowered] = value

        host = headers.get("host")
        if (
            host is None
            or not host
            or "," in host
            or any(character.isspace() for character in host)
        ):
            raise ValueError("one Host header is required")
        if "transfer-encoding" in headers:
            raise ValueError("Transfer-Encoding is not supported")
        if "connection" in headers:
            _http_tokens(headers["connection"])
        content_length = headers.get("content-length")
        if content_length is not None:
            if (
                not content_length
                or any(character not in "0123456789" for character in content_length)
                or int(content_length, 10) != 0
            ):
                raise ValueError("request bodies are not supported")
        return lines[0], headers

    def _writer_loop(self, client: _Client) -> None:
        while not client.closed.is_set():
            payload: bytes | None = None
            with client.queue_lock:
                try:
                    payload = client.queue.get_nowait()
                except Empty:
                    pass
                else:
                    client.queued_bytes = max(
                        0,
                        client.queued_bytes - len(payload),
                    )
            if payload is None:
                client.closed.wait(0.05)
                continue
            try:
                with client.send_lock:
                    if client.closed.is_set() or client.close_sent.is_set():
                        return
                    client.sock.sendall(payload)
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
                fin, opcode, payload = self._recv_client_frame(
                    client,
                    fragmented=fragmented,
                )
                if opcode == 0x8:
                    self._validate_close_payload(payload)
                    self._send_websocket_close_payload(
                        client,
                        payload,
                        lock_timeout=_CLOSE_FRAME_LOCK_TIMEOUT_SECONDS,
                    )
                    break
                if opcode == 0x9:
                    with client.send_lock:
                        client.sock.sendall(_websocket_frame(payload, opcode=0xA))
                elif opcode == 0x0:
                    fragmented_payload.extend(payload)
                    if len(fragmented_payload) > MAX_WEBSOCKET_MESSAGE_BYTES:
                        raise WebSocketProtocolError(
                            "fragmented message is too large"
                        )
                    if fin and fragmented_opcode == 0x1:
                        try:
                            fragmented_payload.decode("utf-8")
                        except UnicodeDecodeError as exc:
                            raise WebSocketProtocolError(
                                "invalid text payload",
                                close_code=1007,
                            ) from exc
                    fragmented = not fin
                    if fin:
                        fragmented_opcode = 0
                        fragmented_payload.clear()
                elif opcode in {0x1, 0x2}:
                    fragmented = not fin
                    if fin and opcode == 0x1:
                        try:
                            payload.decode("utf-8")
                        except UnicodeDecodeError as exc:
                            raise WebSocketProtocolError(
                                "invalid text payload",
                                close_code=1007,
                            ) from exc
                    elif not fin:
                        fragmented_opcode = opcode
                        fragmented_payload = bytearray(payload)
            except socket.timeout:
                continue
            except WebSocketProtocolError as exc:
                sent = self._send_websocket_close(
                    client,
                    exc.close_code,
                    lock_timeout=_CLOSE_FRAME_LOCK_TIMEOUT_SECONDS,
                )
                if sent:
                    self._drain_after_websocket_close(client)
                break
            except (ConnectionError, OSError):
                break
        self._drop_client(
            client,
            count=False,
            close_code=1001 if self._stop.is_set() else None,
        )

    def _recv_client_frame(
        self,
        client: _Client,
        *,
        fragmented: bool | None = None,
    ) -> tuple[bool, int, bytes]:
        header = self._recv_exact(client, 2)
        first, second = header
        fin = bool(first & 0x80)
        if first & 0x70:
            raise WebSocketProtocolError("reserved WebSocket bits are not supported")
        opcode = first & 0x0F
        if opcode not in {0x0, 0x1, 0x2, 0x8, 0x9, 0xA} or not second & 0x80:
            raise WebSocketProtocolError("invalid or unmasked client frame")
        length_marker = second & 0x7F
        if opcode >= 0x8 and (not fin or length_marker > 125):
            raise WebSocketProtocolError(
                "oversized or fragmented control frame"
            )
        if fragmented is not None:
            if opcode == 0x0 and not fragmented:
                raise WebSocketProtocolError("unexpected continuation frame")
            if opcode in {0x1, 0x2} and fragmented:
                raise WebSocketProtocolError(
                    "new data frame during fragmented message"
                )
        length = length_marker
        if length_marker == 126:
            (length,) = struct.unpack(">H", self._recv_exact(client, 2))
            if length < 126:
                raise WebSocketProtocolError(
                    "non-minimal 126 payload length encoding"
                )
        elif length_marker == 127:
            (length,) = struct.unpack(">Q", self._recv_exact(client, 8))
            if length <= 0xFFFF:
                raise WebSocketProtocolError(
                    "non-minimal 127 payload length encoding"
                )
        if length > MAX_WEBSOCKET_MESSAGE_BYTES:
            raise WebSocketProtocolError("oversized WebSocket frame")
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
    def _validate_close_payload(payload: bytes) -> None:
        if len(payload) == 1:
            raise WebSocketProtocolError("invalid close payload")
        if len(payload) >= 2:
            (code,) = struct.unpack(">H", payload[:2])
            if not (code in range(1000, 1015) and code not in {1004, 1005, 1006}) and not (
                3000 <= code <= 4999
            ):
                raise WebSocketProtocolError("invalid close code")
            try:
                payload[2:].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WebSocketProtocolError(
                    "invalid close reason",
                    close_code=1007,
                ) from exc

    @staticmethod
    def _valid_close_payload(payload: bytes) -> bool:
        try:
            EgressServer._validate_close_payload(payload)
        except WebSocketProtocolError:
            return False
        return True

    @staticmethod
    def _send_websocket_close_payload(
        client: _Client,
        payload: bytes,
        *,
        lock_timeout: float = 0.0,
    ) -> bool:
        if len(payload) > 125:
            return False
        if lock_timeout > 0:
            acquired = client.send_lock.acquire(timeout=lock_timeout)
        else:
            acquired = client.send_lock.acquire(blocking=False)
        if not acquired:
            return False
        try:
            if client.close_sent.is_set():
                return False
            client.close_sent.set()
            frame = _websocket_frame(payload, opcode=0x8)
            previous_timeout = client.sock.gettimeout()
            try:
                client.sock.setblocking(False)
                return client.sock.send(frame) == len(frame)
            finally:
                client.sock.settimeout(previous_timeout)
        except OSError:
            return False
        finally:
            client.send_lock.release()

    def _send_websocket_close(
        self,
        client: _Client,
        code: int,
        *,
        lock_timeout: float = 0.0,
    ) -> bool:
        return self._send_websocket_close_payload(
            client,
            struct.pack(">H", code),
            lock_timeout=lock_timeout,
        )

    @staticmethod
    def _drain_after_websocket_close(client: _Client) -> None:
        """Half-close and briefly drain peer bytes so Windows does not send RST."""
        try:
            client.sock.shutdown(socket.SHUT_WR)
        except OSError:
            return
        try:
            deadline = time.monotonic() + 0.05
            remaining = 64 * 1024
            while remaining > 0:
                timeout = deadline - time.monotonic()
                if timeout <= 0:
                    break
                client.sock.settimeout(timeout)
                chunk = client.sock.recv(min(4096, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, socket.timeout):
            pass

    def _drop_client(
        self,
        client: _Client,
        *,
        count: bool,
        close_code: int | None = None,
    ) -> None:
        with client.close_lock:
            with self._lock:
                existed = client in self._clients
                if existed and count:
                    self._dropped_clients += 1
                first_close = not client.closed.is_set()
                if first_close:
                    client.closed.set()
            if first_close:
                if close_code is not None:
                    self._send_websocket_close(
                        client,
                        close_code,
                    )
                with client.queue_lock:
                    while True:
                        try:
                            client.queue.get_nowait()
                        except Empty:
                            break
                    client.queued_bytes = 0
                try:
                    client.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    client.sock.close()
                except OSError:
                    pass
            with self._lock:
                self._clients.discard(client)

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
            405: "Method Not Allowed",
            503: "Service Unavailable",
        }[status]
        allow = "Allow: GET\r\n" if status == 405 else ""
        conn.sendall(
            f"HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\n"
            f"{allow}Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode("ascii")
            + payload
        )
        try:
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        conn.close()

    @staticmethod
    def _send_http_stream(
        conn: socket.socket,
        stream: "ClipHttpStream",
    ) -> None:
        if stream.status != 200 or stream.handle is None:
            EgressServer._send_http_bytes(
                conn,
                stream.status,
                b"",
                stream.content_type,
            )
            return
        try:
            conn.sendall(
                EgressServer._http_bytes_headers(
                    stream.status,
                    stream.length,
                    stream.content_type,
                )
            )
            remaining = stream.length
            while remaining:
                chunk = stream.handle.read(
                    min(_CLIP_SEND_CHUNK_BYTES, remaining)
                )
                if not isinstance(chunk, bytes) or not chunk:
                    break
                conn.sendall(chunk)
                remaining -= len(chunk)
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        finally:
            conn.close()

    @staticmethod
    def _send_http_bytes(
        conn: socket.socket, status: int, body: bytes, content_type: str | None
    ) -> None:
        """Send a raw (possibly binary) HTTP body — the audio clip route.

        202 and 404 carry an empty body; 200 carries the clip bytes with its
        declared ``Content-Type``.
        """
        try:
            conn.sendall(
                EgressServer._http_bytes_headers(
                    status,
                    len(body),
                    content_type,
                )
            )
            for offset in range(0, len(body), _CLIP_SEND_CHUNK_BYTES):
                conn.sendall(body[offset : offset + _CLIP_SEND_CHUNK_BYTES])
            conn.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        conn.close()

    @staticmethod
    def _http_bytes_headers(
        status: int,
        content_length: int,
        content_type: str | None,
    ) -> bytes:
        reason = {
            200: "OK",
            202: "Accepted",
            404: "Not Found",
            503: "Service Unavailable",
        }.get(status, "Not Found")
        headers = f"HTTP/1.1 {status} {reason}\r\n"
        if content_type is not None:
            headers += f"Content-Type: {content_type}\r\n"
        headers += (
            f"Content-Length: {content_length}\r\n"
            "Connection: close\r\n\r\n"
        )
        return headers.encode("ascii")
