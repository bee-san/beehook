"""Bounded host-side decoding for untrusted capture fragments."""

from __future__ import annotations

import codecs

from .model import CapturedEvent, Decoded, Diagnostic, StreamId


_CP932_NAMES = frozenset(
    {
        "932",
        "cp932",
        "ms932",
        "mskanji",
        "ms-kanji",
        "shift-jis",
        "shift_jis",
        "sjis",
        "s-jis",
    }
)


class Decoder:
    """Decode validated raw capture bytes without target-process access."""

    def __init__(
        self,
        *,
        max_fragment_bytes: int = 65536,
        max_pending_streams: int = 64,
    ) -> None:
        if not 1 <= max_fragment_bytes <= 65536 or max_pending_streams < 1:
            raise ValueError("decoder bounds must be positive and fragment bytes <= 65536")
        self._max_fragment_bytes = max_fragment_bytes
        self._max_pending_streams = max_pending_streams
        self._pending: dict[StreamId, tuple[bytes, str]] = {}

    def decode(
        self,
        event: CapturedEvent,
        *,
        single_char: bool = False,
        big_endian: bool = False,
    ) -> Decoded | None:
        if not event.payload or len(event.payload) > self._max_fragment_bytes:
            raise ValueError("fragment length is outside the configured bound")
        try:
            codec = codecs.lookup(event.encoding).name
        except LookupError as exc:
            raise ValueError(f"unknown encoding label {event.encoding!r}") from exc

        payload = event.payload
        if big_endian and len(payload) == 2:
            payload = payload[::-1]
        if single_char and _is_cp932(codec, event.encoding):
            pending = self._pending.pop(event.stream, None)
            if pending is not None:
                lead, pending_codec = pending
                if pending_codec == codec:
                    payload = lead + payload
                else:
                    self._pending[event.stream] = pending
            elif len(payload) == 1 and _is_cp932_lead(payload[0]):
                if len(self._pending) >= self._max_pending_streams:
                    return Decoded(
                        "\ufffd",
                        warnings=(
                            Diagnostic(
                                "warn",
                                "decoder-state-limit",
                                "incomplete character discarded because decoder state is full",
                                event.stream.hook_id,
                                event.stream.call_site,
                            ),
                        ),
                    )
                self._pending[event.stream] = (payload, codec)
                return None

        warnings: tuple[Diagnostic, ...] = ()
        try:
            text = payload.decode(codec, errors="strict")
        except UnicodeDecodeError:
            text = payload.decode(codec, errors="replace")
            warnings = (
                Diagnostic(
                    "warn",
                    "decode-replacement",
                    "fragment contained undecodable bytes that were replaced",
                    event.stream.hook_id,
                    event.stream.call_site,
                ),
            )
        return Decoded(text, warnings=warnings)

    def flush(self, stream: StreamId) -> tuple[Diagnostic, ...]:
        """Discard an incomplete character for ``stream`` and report it."""
        if self._pending.pop(stream, None) is None:
            return ()
        return (
            Diagnostic(
                "warn",
                "incomplete-character",
                "incomplete multibyte character discarded at stream boundary",
                stream.hook_id,
                stream.call_site,
            ),
        )


def _is_cp932(codec: str, label: str) -> bool:
    normalized = label.lower().replace("_", "-")
    return codec == "cp932" or normalized in _CP932_NAMES


def _is_cp932_lead(value: int) -> bool:
    return 0x81 <= value <= 0x9F or 0xE0 <= value <= 0xFC
