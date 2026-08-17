"""Bounded, clock-injected line assembly for decoded capture fragments."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from ._text import truncate_utf16, utf16_code_units
from .clock import Clock
from .hookspec import Assembly
from .model import CapturedEvent, Decoded, DecodedLine, Diagnostic, StreamId


class BoundedEventQueue:
    """A non-blocking FIFO with independent event and payload-byte caps."""

    def __init__(self, *, max_events: int = 256, max_bytes: int = 1 << 20) -> None:
        if max_events < 1 or max_bytes < 1:
            raise ValueError("queue bounds must be positive")
        self._max_events = max_events
        self._max_bytes = max_bytes
        self._events: deque[CapturedEvent] = deque()
        self._byte_size = 0

    @property
    def byte_size(self) -> int:
        return self._byte_size

    def put(self, event: CapturedEvent) -> Diagnostic | None:
        if (
            len(self._events) >= self._max_events
            or self._byte_size + len(event.payload) > self._max_bytes
        ):
            return Diagnostic(
                "warn",
                "event-queue-full",
                "capture event rejected because the bounded queue is full",
                event.stream.hook_id,
                event.stream.call_site,
            )
        self._events.append(event)
        self._byte_size += len(event.payload)
        return None

    def get(self) -> CapturedEvent | None:
        if not self._events:
            return None
        event = self._events.popleft()
        self._byte_size -= len(event.payload)
        return event

    def __len__(self) -> int:
        return len(self._events)


@dataclass(slots=True)
class _StreamState:
    config: Assembly
    fragments: list[str] = field(default_factory=list)
    warnings: list[Diagnostic] = field(default_factory=list)
    encoding: str = ""
    first_ms: float | None = None
    last_ms: float | None = None
    last_fragment: str | None = None
    last_fragment_ms: float | None = None
    fragment_count: int = 0


class LineAssembler:
    """Assemble decoded fragments per stream and assign commit-order sequence ids."""

    def __init__(
        self,
        clock: Clock,
        *,
        max_streams: int = 64,
        max_fragments_per_line: int = 256,
        max_diagnostics: int = 256,
    ) -> None:
        if max_streams < 1 or max_fragments_per_line < 1 or max_diagnostics < 1:
            raise ValueError("assembly bounds must be positive")
        self._clock = clock
        self._max_streams = max_streams
        self._max_fragments = max_fragments_per_line
        self._seq = 0
        self._streams: dict[StreamId, _StreamState] = {}
        self._diagnostics: deque[Diagnostic] = deque(maxlen=max_diagnostics)

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return tuple(self._diagnostics)

    def push(
        self,
        event: CapturedEvent,
        decoded: Decoded,
        config: Assembly,
    ) -> tuple[DecodedLine, ...]:
        _validate_config(config)
        committed = list(self.poll())
        now = self._clock.now_ms()
        state = self._streams.get(event.stream)
        if state is None:
            if len(self._streams) >= self._max_streams:
                self._report(
                    event.stream,
                    "stream-limit",
                    "capture rejected because the live stream bound was reached",
                )
                return tuple(committed)
            state = _StreamState(config)
            self._streams[event.stream] = state
        elif state.config != config:
            if state.fragments:
                committed.append(self._commit(event.stream, state, now))
            self._reset_for_config(state, config)
        else:
            state.config = config

        if (
            config.dedupe_consecutive
            and decoded.text == state.last_fragment
            and state.last_fragment_ms is not None
            and now - state.last_fragment_ms < config.idle_ms
        ):
            if state.fragments:
                state.last_ms = now
            return tuple(committed)
        state.last_fragment = decoded.text
        state.last_fragment_ms = now

        if config.mode == "passthrough":
            state.fragments = [decoded.text]
            state.warnings = list(decoded.warnings)
            if utf16_code_units(
                decoded.text, stop_after=config.max_chars
            ) > config.max_chars:
                state.warnings.append(
                    self._report(
                        event.stream,
                        "line-truncated",
                        "line was truncated at its configured character bound",
                    )
                )
            state.encoding = event.encoding
            state.first_ms = now
            state.last_ms = now
            committed.append(self._commit(event.stream, state, now))
            return tuple(committed)

        if state.first_ms is None:
            state.first_ms = now
        state.last_ms = now
        state.encoding = event.encoding
        state.warnings.extend(decoded.warnings)
        state.fragment_count += 1
        if config.mode == "debounce":
            state.fragments = [decoded.text]
        else:
            state.fragments.append(decoded.text)

        joined = self._joined(state)
        limit_reached = state.fragment_count >= self._max_fragments
        joined_units = utf16_code_units(joined, stop_after=config.max_chars)
        line_limit_reached = joined_units >= config.max_chars
        line_too_long = joined_units > config.max_chars
        if limit_reached:
            state.warnings.append(
                self._report(
                    event.stream,
                    "fragment-limit",
                    "line committed because its fragment bound was reached",
                )
            )
        if line_too_long:
            state.warnings.append(
                self._report(
                    event.stream,
                    "line-truncated",
                    "line was truncated at its configured character bound",
                )
            )
        if limit_reached or line_limit_reached:
            committed.append(self._commit(event.stream, state, now))
        return tuple(committed)

    def poll(self) -> tuple[DecodedLine, ...]:
        now = self._clock.now_ms()
        committed: list[DecodedLine] = []
        expired: list[StreamId] = []
        for stream, state in self._streams.items():
            if (
                state.fragments
                and state.last_ms is not None
                and now - state.last_ms >= state.config.idle_ms
            ):
                committed.append(self._commit(stream, state, now))
            if (
                not state.fragments
                and state.last_fragment_ms is not None
                and now - state.last_fragment_ms >= state.config.idle_ms
            ):
                expired.append(stream)
        for stream in expired:
            del self._streams[stream]
        return tuple(committed)

    def flush_all(self) -> tuple[DecodedLine, ...]:
        now = self._clock.now_ms()
        return tuple(
            self._commit(stream, state, now)
            for stream, state in self._streams.items()
            if state.fragments
        )

    def _joined(self, state: _StreamState) -> str:
        fragments = state.fragments
        if state.config.reverse:
            fragments = list(reversed(fragments))
        return state.config.separator.join(fragments)

    def _commit(
        self,
        stream: StreamId,
        state: _StreamState,
        now: float,
    ) -> DecodedLine:
        text = truncate_utf16(self._joined(state), state.config.max_chars)
        self._seq += 1
        line = DecodedLine(
            self._seq,
            stream,
            text,
            state.encoding,
            state.first_ms if state.first_ms is not None else now,
            now,
            tuple(state.warnings),
        )
        state.fragments.clear()
        state.warnings.clear()
        state.encoding = ""
        state.first_ms = None
        state.last_ms = None
        state.fragment_count = 0
        return line

    @staticmethod
    def _reset_for_config(state: _StreamState, config: Assembly) -> None:
        state.config = config
        state.fragments.clear()
        state.warnings.clear()
        state.encoding = ""
        state.first_ms = None
        state.last_ms = None
        state.last_fragment = None
        state.last_fragment_ms = None
        state.fragment_count = 0

    def _report(self, stream: StreamId, code: str, message: str) -> Diagnostic:
        diagnostic = Diagnostic(
            "warn", code, message, stream.hook_id, stream.call_site
        )
        self._diagnostics.append(diagnostic)
        return diagnostic


def _validate_config(config: Assembly) -> None:
    if config.mode not in ("passthrough", "debounce", "accumulate"):
        raise ValueError("unknown assembly mode")
    if not 1 <= config.idle_ms <= 10000:
        raise ValueError("idle_ms must be in 1..10000")
    if not isinstance(config.separator, str):
        raise ValueError("separator must be a string of at most 8 characters")
    try:
        separator_units = utf16_code_units(config.separator, stop_after=8)
    except ValueError as exc:
        raise ValueError("separator contains invalid Unicode") from exc
    if separator_units > 8:
        raise ValueError("separator must be a string of at most 8 characters")
    if not 1 <= config.max_chars <= 100000:
        raise ValueError("max_chars must be in 1..100000")
