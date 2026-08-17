"""Bounded host-side decoding for untrusted capture fragments."""

from __future__ import annotations

import codecs
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType, ModuleType
from typing import Callable, Mapping, cast

from ._text import utf16_code_units
from .bounds import BoundsError, require_module_rva
from .diagnostics import DiagnosticCode, DiagnosticSink
from .model import CapturedEvent, Decoded, Diagnostic, GlyphMeasurement, StreamId
from .profile import ProfileError, _read_resource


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

MAX_DECODED_TEXT_UTF16_UNITS = 100_000
MAX_DECODED_WARNINGS = 256
MAX_DECODED_GLYPHS = 2000
MAX_GLYPH_TEXT_UTF16_UNITS = 32
MAX_GLYPH_DIMENSION = 4096
MAX_COORDINATE_MAGNITUDE = 32_768
_MAX_WARNING_CODE_UTF16_UNITS = 64
_MAX_WARNING_MESSAGE_UTF16_UNITS = 2000
_MAX_HOOK_ID_UTF16_UNITS = 64
_MAX_PROFILE_DECODER_BYTES = 1 << 20
_MAX_TABLE_RESOURCE_BYTES = 16 << 20
_MAX_PENDING_CHARACTER_BYTES = 8
_HOOK_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")


@dataclass(frozen=True, slots=True)
class _PendingDecode:
    payload: bytes
    state_key: str


class Decoder:
    """Decode validated raw capture bytes without target-process access."""

    def __init__(
        self,
        *,
        max_fragment_bytes: int = 65536,
        max_pending_streams: int = 64,
        profile_dir: str | Path | None = None,
        diagnostic_sink: DiagnosticSink | None = None,
    ) -> None:
        if not 1 <= max_fragment_bytes <= 65536 or max_pending_streams < 1:
            raise ValueError("decoder bounds must be positive and fragment bytes <= 65536")
        self._max_fragment_bytes = max_fragment_bytes
        self._max_pending_streams = max_pending_streams
        self._pending: dict[StreamId, _PendingDecode] = {}
        self._profile_dir = Path(profile_dir) if profile_dir is not None else None
        self._profile_decoders: dict[str, tuple[ProfileDecoder, Tables]] = {}
        self._table_decoders: dict[str, TableCodec] = {}
        self._diagnostic_sink = (
            diagnostic_sink if diagnostic_sink is not None else DiagnosticSink()
        )

    @property
    def diagnostics(self) -> tuple[Diagnostic, ...]:
        return self._diagnostic_sink.emitted()

    def decode(
        self,
        event: CapturedEvent,
        *,
        single_char: bool = False,
        big_endian: bool = False,
    ) -> Decoded | None:
        if not event.payload or len(event.payload) > self._max_fragment_bytes:
            raise ValueError("fragment length is outside the configured bound")
        if event.encoding.startswith("decoder:"):
            return self._decode_profile(event)
        if event.encoding.startswith("table:"):
            return self._decode_table(event)
        try:
            codec = codecs.lookup(event.encoding).name
        except LookupError as exc:
            raise ValueError(f"unknown encoding label {event.encoding!r}") from exc

        payload = event.payload
        if big_endian and len(payload) == 2:
            payload = payload[::-1]
        state_warnings: list[Diagnostic] = []
        if single_char and _is_cp932(codec, event.encoding):
            state_key = f"codec:{codec}"
            pending, discarded = self._take_pending(event.stream, state_key)
            state_warnings.extend(discarded)
            if pending:
                payload = pending + payload
            elif len(payload) == 1 and _is_cp932_lead(payload[0]):
                if not self._store_pending(event.stream, state_key, payload):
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
                return None

        warnings = state_warnings
        try:
            text = payload.decode(codec, errors="strict")
        except UnicodeDecodeError:
            text = payload.decode(codec, errors="replace")
            warnings.append(
                Diagnostic(
                    "warn",
                    "decode-replacement",
                    "fragment contained undecodable bytes that were replaced",
                    event.stream.hook_id,
                    event.stream.call_site,
                )
            )
        return Decoded(text, warnings=tuple(warnings))

    def _decode_profile(self, event: CapturedEvent) -> Decoded | None:
        if self._profile_dir is None:
            raise ValueError("decoder encoding requires a profile directory")
        decoder_file = event.encoding.removeprefix("decoder:")
        if not decoder_file:
            raise ValueError("decoder encoding must name a profile decoder")
        try:
            loaded = self._profile_decoders.get(decoder_file)
            if loaded is None:
                loaded = (
                    load_profile_decoder(self._profile_dir, decoder_file),
                    load_charset_tables(self._profile_dir),
                )
                self._profile_decoders[decoder_file] = loaded
            decoder, tables = loaded
            return decoder.decode(
                event.payload,
                tables,
                DecodeContext(
                    hook_id=event.stream.hook_id,
                    encoding=event.encoding,
                ),
            )
        except Exception:
            self._diagnostic_sink.report_failure(
                DiagnosticCode.DECODE,
                hook_id=event.stream.hook_id,
                call_site=event.stream.call_site,
            )
            return None

    def _decode_table(self, event: CapturedEvent) -> Decoded | None:
        if self._profile_dir is None:
            raise ValueError("table encoding requires a profile directory")
        state_key = f"table:{event.encoding}"
        try:
            loaded = self._table_decoders.get(event.encoding)
            if loaded is None:
                loaded = load_table_codec(self._profile_dir, event.encoding)
                self._table_decoders[event.encoding] = loaded
            pending, discarded = self._take_pending(event.stream, state_key)
            decoded, trailing = loaded.decode_fragment(
                event,
                prefix=pending,
                preserve_trailing_prefix=True,
            )
            decoded = _with_warnings(decoded, discarded)
            if trailing:
                if self._store_pending(event.stream, state_key, trailing):
                    return decoded
                state_limit = Diagnostic(
                    "warn",
                    "decoder-state-limit",
                    "incomplete character discarded because decoder state is full",
                    event.stream.hook_id,
                    event.stream.call_site,
                )
                return _with_warnings(decoded, (state_limit,), text_suffix="\ufffd")
            return decoded
        except Exception:
            self._pending.pop(event.stream, None)
            self._diagnostic_sink.report_failure(
                DiagnosticCode.DECODE,
                hook_id=event.stream.hook_id,
                call_site=event.stream.call_site,
            )
            return None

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

    def _take_pending(
        self,
        stream: StreamId,
        state_key: str,
    ) -> tuple[bytes, tuple[Diagnostic, ...]]:
        pending = self._pending.pop(stream, None)
        if pending is None:
            return b"", ()
        if pending.state_key == state_key:
            return pending.payload, ()
        return b"", (
            Diagnostic(
                "warn",
                "incomplete-character",
                "incomplete multibyte character discarded when decoder changed",
                stream.hook_id,
                stream.call_site,
            ),
        )

    def _store_pending(
        self,
        stream: StreamId,
        state_key: str,
        payload: bytes,
    ) -> bool:
        if stream not in self._pending and len(self._pending) >= self._max_pending_streams:
            return False
        self._pending[stream] = _PendingDecode(payload, state_key)
        return True


def _is_cp932(codec: str, label: str) -> bool:
    normalized = label.lower().replace("_", "-")
    return codec == "cp932" or normalized in _CP932_NAMES


def _is_cp932_lead(value: int) -> bool:
    return 0x81 <= value <= 0x9F or 0xE0 <= value <= 0xFC


# --- profile decoder.py dispatch (plan Part 8, M8) --------------------------
#
# Some engines store text as neither a codepage string nor a flat run of table
# indices. MAGES/SC3 ships uint16 codes where the high bit marks a control, and
# turning them into a sentence is a stateful walk. That walk lives with the
# profile that needs it, as a single pure host-side function selected by
# ``encoding = "decoder:<file>"``. ``decode.py`` parses the profile's tables and
# imports the module; the module never touches the target or the filesystem.

_TBL_ENTRY_RE = re.compile(r"^\s*([0-9A-Fa-f]{1,6})\s*=(.*)$")
_TBL_RANGE_RE = re.compile(r"^\s*\[([0-9A-Fa-f]{1,6})-([0-9A-Fa-f]{1,6})\]\s*=(.*)$")
_TBL_SINGLE_RE = re.compile(r"^\s*\[([0-9A-Fa-f]{1,6})\]\s*=(.*)$")
_MAX_CHARSET_ENTRIES = 1 << 20
_MAX_TABLE_VALUE_CHARS = 256


class DecoderError(ValueError):
    """A profile decoder module or its tables are malformed or unsafe."""


@dataclass(frozen=True, slots=True)
class TableCodec:
    entries: Mapping[bytes, str]
    lengths: tuple[int, ...]
    prefixes: frozenset[bytes]
    fixed_width: int | None
    fallback: str | None

    def decode(self, event: CapturedEvent) -> Decoded:
        decoded, trailing = self.decode_fragment(event)
        if trailing:
            warning = Diagnostic(
                "warn",
                "decode-replacement",
                "fragment contained undecodable bytes that were replaced",
                event.stream.hook_id,
                event.stream.call_site,
            )
            result = _with_warnings(decoded, (warning,), text_suffix="\ufffd")
            assert result is not None
            return result
        return decoded if decoded is not None else Decoded("")

    def decode_fragment(
        self,
        event: CapturedEvent,
        *,
        prefix: bytes = b"",
        preserve_trailing_prefix: bool = False,
    ) -> tuple[Decoded | None, bytes]:
        payload = prefix + event.payload
        parts: list[str] = []
        unmapped = False
        replacement = False
        trailing = b""
        index = 0
        decoded_units = 0

        def append_bounded(text: str) -> None:
            nonlocal decoded_units
            remaining = MAX_DECODED_TEXT_UTF16_UNITS - decoded_units
            try:
                units = utf16_code_units(text, stop_after=remaining)
            except ValueError as exc:
                raise DecoderError("table value contains invalid Unicode") from exc
            if units > remaining:
                raise DecoderError("decoded table text exceeds the UTF-16 unit limit")
            parts.append(text)
            decoded_units += units

        while index < len(payload):
            remainder = payload[index:]
            if preserve_trailing_prefix and (
                remainder in self.prefixes
                or (
                    self.fixed_width is not None
                    and len(remainder) < self.fixed_width
                )
            ):
                trailing = remainder
                break
            match = self._match(payload, index)
            if match is not None:
                value, size = match
                append_bounded(value)
                index += size
                continue
            if remainder in self.prefixes:
                trailing = remainder
                break
            if self.fallback is not None:
                text, size, replaced, incomplete = _decode_fallback_character(
                    payload, index, self.fallback
                )
                if incomplete:
                    trailing = payload[index : index + size]
                    break
                append_bounded(text)
                replacement = replacement or replaced
                index += size
                continue

            size = (
                self.fixed_width
                if self.fixed_width is not None
                and index + self.fixed_width <= len(payload)
                else 1
            )
            raw = payload[index : index + size]
            if size == 1:
                append_bounded(f"(${raw[0]:02x})")
            else:
                code = int.from_bytes(raw, "big")
                append_bounded(f"(#{code:0{size * 2}x})")
            unmapped = True
            index += size

        warnings: list[Diagnostic] = []
        if unmapped:
            warnings.append(
                Diagnostic(
                    "warn",
                    "table-unmapped",
                    "fragment contained codes missing from its character table",
                    event.stream.hook_id,
                    event.stream.call_site,
                )
            )
        if replacement:
            warnings.append(
                Diagnostic(
                    "warn",
                    "decode-replacement",
                    "fragment contained undecodable bytes that were replaced",
                    event.stream.hook_id,
                    event.stream.call_site,
                )
            )
        if not parts and not warnings:
            return None, trailing
        return Decoded("".join(parts), warnings=tuple(warnings)), trailing

    def _match(self, payload: bytes, index: int) -> tuple[str, int] | None:
        for size in self.lengths:
            if index + size > len(payload):
                continue
            value = self.entries.get(payload[index : index + size])
            if value is not None:
                return value, size
        return None


def _decode_fallback_character(
    payload: bytes, index: int, codec: str
) -> tuple[str, int, bool, bool]:
    decoder = codecs.getincrementaldecoder(codec)(errors="strict")
    end = index
    while end < len(payload):
        end += 1
        try:
            text = decoder.decode(payload[end - 1 : end], final=False)
        except UnicodeDecodeError:
            return "\ufffd", 1, True, False
        if text:
            return text, end - index, False, False
    pending_size = end - index
    if 0 < pending_size <= _MAX_PENDING_CHARACTER_BYTES:
        return "", pending_size, False, True
    try:
        text = decoder.decode(b"", final=True)
    except UnicodeDecodeError:
        return "\ufffd", max(1, pending_size), True, False
    if text:
        return text, pending_size, False, False
    return "\ufffd", max(1, pending_size), True, False


def _with_warnings(
    decoded: Decoded | None,
    warnings: tuple[Diagnostic, ...],
    *,
    text_suffix: str = "",
) -> Decoded | None:
    if decoded is None and not warnings and not text_suffix:
        return None
    if decoded is None:
        return Decoded(text_suffix, warnings=warnings)
    return Decoded(
        decoded.text + text_suffix,
        glyph_text=decoded.glyph_text,
        warnings=decoded.warnings + warnings,
    )


@dataclass(frozen=True, slots=True)
class Tables:
    """The profile's parsed charset, override, and compound tables.

    ``charset`` maps an engine glyph index to its character(s) (overrides already
    resolved in). ``compounds`` maps a *character* — the result of a charset
    lookup — to its multi-character expansion (plan Part 8: compounds are keyed
    by character, never by code, because one code can expand to several chars).
    Both are read-only so a decoder module cannot mutate shared session state.
    """

    charset: Mapping[int, str] = field(default_factory=lambda: MappingProxyType({}))
    compounds: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))


def load_table_codec(profile_dir: str | Path, encoding: str) -> TableCodec:
    table_spec = encoding.removeprefix("table:")
    table_name, separator, fallback_label = table_spec.partition("|")
    if not table_name:
        raise DecoderError("table encoding must name a character table")
    fallback: str | None = None
    if separator:
        if not fallback_label:
            raise DecoderError("table encoding fallback must name a codec")
        try:
            fallback = codecs.lookup(fallback_label).name
        except LookupError as exc:
            raise DecoderError(
                f"unknown table fallback encoding {fallback_label!r}"
            ) from exc

    table_text = _read_table(Path(profile_dir), table_name, required=True)
    assert table_text is not None
    entries = _parse_runtime_table(table_text)
    if not entries:
        raise DecoderError(f"character table {table_name!r} is empty")
    lengths = tuple(sorted({len(key) for key in entries}, reverse=True))
    fixed_width = lengths[0] if len(lengths) == 1 else None
    return TableCodec(
        entries=MappingProxyType(entries),
        lengths=lengths,
        prefixes=frozenset(
            key[:size]
            for key in entries
            for size in range(1, len(key))
        ),
        fixed_width=fixed_width,
        fallback=fallback,
    )


def _parse_runtime_table(text: str) -> dict[bytes, str]:
    entries: dict[bytes, str] = {}
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        range_match = _TBL_RANGE_RE.match(line)
        if range_match:
            lo_text, hi_text, value = range_match.groups()
            lo = int(lo_text, 16)
            hi = int(hi_text, 16)
            width = max((len(lo_text) + 1) // 2, (len(hi_text) + 1) // 2)
            count = hi - lo + 1
            if lo > hi or count > _MAX_CHARSET_ENTRIES:
                raise DecoderError(f"invalid table range {line!r}")
            bounded_value = _bounded_table_value(value)
            for code in range(lo, hi + 1):
                key = code.to_bytes(width, "big")
                if key not in entries and len(entries) >= _MAX_CHARSET_ENTRIES:
                    raise DecoderError("table has too many entries")
                entries[key] = bounded_value
            continue
        single_bracket = _TBL_SINGLE_RE.match(line)
        entry = _TBL_ENTRY_RE.match(line)
        match = single_bracket or entry
        if match is None:
            raise DecoderError(f"malformed table entry {line!r}")
        key_text, value = match.groups()
        padded = key_text if len(key_text) % 2 == 0 else f"0{key_text}"
        key = bytes.fromhex(padded)
        if key not in entries and len(entries) >= _MAX_CHARSET_ENTRIES:
            raise DecoderError("table has too many entries")
        entries[key] = _bounded_table_value(value)
    return entries


def _bounded_table_value(value: str) -> str:
    try:
        units = utf16_code_units(value, stop_after=_MAX_TABLE_VALUE_CHARS)
    except ValueError as exc:
        raise DecoderError("table value contains invalid Unicode") from exc
    if units > _MAX_TABLE_VALUE_CHARS:
        raise DecoderError(
            f"table value exceeds {_MAX_TABLE_VALUE_CHARS} characters"
        )
    return value


@dataclass(frozen=True, slots=True)
class DecodeContext:
    """What a profile decoder is told about the event it is decoding.

    Deliberately narrow (D4/D19): the hook id and encoding label for diagnostics,
    and the validated geometry entries when the event carried any (empty when the
    profile declares no geometry). No target access, no raw addresses.
    """

    hook_id: str
    encoding: str
    glyphs: tuple = ()


DecodeFn = Callable[[bytes, Tables, DecodeContext], Decoded]


def validate_decoded(value: object, *, decoder_name: str) -> Decoded:
    """Deeply validate the untrusted return value of a profile decoder."""
    if type(value) is not Decoded:
        raise TypeError(f"profile decoder {decoder_name!r} must return exactly Decoded")
    result = cast(Decoded, value)
    _validate_text(
        result.text,
        name="decoded text",
        max_units=MAX_DECODED_TEXT_UTF16_UNITS,
        allow_empty=True,
    )

    if type(result.glyph_text) is not tuple:
        raise TypeError("decoded glyph_text must be exactly a tuple")
    if len(result.glyph_text) > MAX_DECODED_GLYPHS:
        raise ValueError("decoded glyph_text exceeds its entry bound")
    for glyph in result.glyph_text:
        _validate_decoded_glyph(glyph)

    if type(result.warnings) is not tuple:
        raise TypeError("decoded warnings must be exactly a tuple")
    if len(result.warnings) > MAX_DECODED_WARNINGS:
        raise ValueError("decoded warnings exceed their entry bound")
    for warning in result.warnings:
        _validate_decoded_warning(warning)
    return result


def _validate_text(
    value: object,
    *,
    name: str,
    max_units: int,
    allow_empty: bool,
) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be exactly a str")
    text = cast(str, value)
    if not allow_empty and not text:
        raise ValueError(f"{name} must be non-empty")
    try:
        units = utf16_code_units(text, stop_after=max_units)
    except ValueError as exc:
        raise ValueError(f"{name} contains invalid Unicode") from exc
    if units > max_units:
        raise ValueError(f"{name} exceeds its UTF-16 code-unit bound")
    return text


def _validate_decoded_glyph(value: object) -> None:
    if type(value) is not GlyphMeasurement:
        raise TypeError("decoded glyph_text entries must be exactly GlyphMeasurement")
    glyph = cast(GlyphMeasurement, value)
    if type(glyph.engine_index) is not int or not (
        0 <= glyph.engine_index < MAX_DECODED_GLYPHS
    ):
        raise ValueError("decoded glyph engine_index is outside its bound")
    for name, coordinate in (("x", glyph.x), ("y", glyph.y)):
        if type(coordinate) is not int:
            raise TypeError(f"decoded glyph {name} must be exactly an int")
        if not -MAX_COORDINATE_MAGNITUDE <= coordinate <= MAX_COORDINATE_MAGNITUDE:
            raise ValueError(f"decoded glyph {name} is outside its bound")
    for name, dimension in (("width", glyph.width), ("height", glyph.height)):
        if type(dimension) is not int:
            raise TypeError(f"decoded glyph {name} must be exactly an int")
        if not 0 <= dimension <= MAX_GLYPH_DIMENSION:
            raise ValueError(f"decoded glyph {name} is outside its bound")
    _validate_text(
        glyph.text,
        name="decoded glyph text",
        max_units=MAX_GLYPH_TEXT_UTF16_UNITS,
        allow_empty=False,
    )


def _validate_decoded_warning(value: object) -> None:
    if type(value) is not Diagnostic:
        raise TypeError("decoded warning entries must be exactly Diagnostic")
    warning = cast(Diagnostic, value)
    if type(warning.level) is not str or warning.level not in (
        "info",
        "warn",
        "error",
    ):
        raise ValueError("decoded warning level is invalid")
    _validate_text(
        warning.code,
        name="decoded warning code",
        max_units=_MAX_WARNING_CODE_UTF16_UNITS,
        allow_empty=False,
    )
    _validate_text(
        warning.message,
        name="decoded warning message",
        max_units=_MAX_WARNING_MESSAGE_UTF16_UNITS,
        allow_empty=False,
    )
    hook_id = _validate_text(
        warning.hook_id,
        name="decoded warning hook_id",
        max_units=_MAX_HOOK_ID_UTF16_UNITS,
        allow_empty=True,
    )
    if hook_id and _HOOK_ID_RE.fullmatch(hook_id) is None:
        raise ValueError("decoded warning hook_id is invalid")
    call_site = _validate_text(
        warning.call_site,
        name="decoded warning call_site",
        max_units=64,
        allow_empty=True,
    )
    if call_site:
        try:
            require_module_rva(call_site)
        except BoundsError as exc:
            raise ValueError("decoded warning call_site is invalid") from exc


@dataclass(frozen=True, slots=True)
class ProfileDecoder:
    """A loaded profile ``decode`` function, wrapped so its result is validated."""

    name: str
    _fn: DecodeFn

    def decode(self, payload: bytes, tables: Tables, ctx: DecodeContext) -> Decoded:
        result = self._fn(payload, tables, ctx)
        return validate_decoded(result, decoder_name=self.name)


def _parse_table(text: str) -> tuple[dict[int, str], dict[int, str]]:
    """Parse a ``.tbl``-style table into (single-code entries, range/compound entries).

    ``XXXX=text`` is a single code point; ``[XXXX]=text`` / ``[XXXX-YYYY]=text``
    are the bracketed forms the compound map uses (ranges expand to one entry per
    code point). A trailing ``\\r`` is stripped so CRLF files parse; blank lines
    and ``#`` comments are ignored.
    """
    singles: dict[int, str] = {}
    bracketed: dict[int, str] = {}
    for raw in text.splitlines():
        line = raw.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        range_match = _TBL_RANGE_RE.match(line)
        if range_match:
            lo = int(range_match.group(1), 16)
            hi = int(range_match.group(2), 16)
            value = _bounded_table_value(range_match.group(3))
            entry_count = hi - lo + 1
            if lo > hi or entry_count > _MAX_CHARSET_ENTRIES:
                raise DecoderError(f"invalid table range {line!r}")
            for code in range(lo, hi + 1):
                if code in singles:
                    continue
                if (
                    code not in bracketed
                    and len(singles) + len(bracketed) >= _MAX_CHARSET_ENTRIES
                ):
                    raise DecoderError("table has too many entries")
                bracketed[code] = value
            continue
        single_bracket = _TBL_SINGLE_RE.match(line)
        if single_bracket:
            code = int(single_bracket.group(1), 16)
            if code in singles:
                continue
            if (
                code not in bracketed
                and len(singles) + len(bracketed) >= _MAX_CHARSET_ENTRIES
            ):
                raise DecoderError("table has too many entries")
            bracketed[code] = _bounded_table_value(single_bracket.group(2))
            continue
        entry = _TBL_ENTRY_RE.match(line)
        if entry is None:
            raise DecoderError(f"malformed table entry {line!r}")
        code = int(entry.group(1), 16)
        replaced_bracket = bracketed.pop(code, None)
        if (
            code not in singles
            and len(singles) + len(bracketed) >= _MAX_CHARSET_ENTRIES
        ):
            if replaced_bracket is not None:
                bracketed[code] = replaced_bracket
            raise DecoderError("table has too many entries")
        singles[code] = _bounded_table_value(entry.group(2))
    return singles, bracketed


def load_charset_tables(
    profile_dir: str | Path,
    *,
    charset: str = "charset.txt",
    overrides: str | None = "overrides.txt",
    compounds: str | None = "compound.map",
) -> Tables:
    """Parse the profile's charset (+ optional overrides + compound map) once.

    Overrides are resolved into the charset before any runtime code is seen
    (plan Part 8's two-``0x8000``-conventions bite). Compounds are then re-keyed
    from code to the resulting character, so expansion is applied by character.
    Files named but absent are refused; only ``overrides``/``compounds`` may be
    disabled by passing ``None``.
    """
    directory = Path(profile_dir)

    charset_text = _read_table(directory, charset, required=True)
    assert charset_text is not None  # required=True never returns None
    charset_map, charset_ranges = _parse_table(charset_text)
    if len(charset_map) + len(charset_ranges) > _MAX_CHARSET_ENTRIES:
        raise DecoderError("charset table is implausibly large")
    resolved: dict[int, str] = dict(charset_ranges)
    resolved.update(charset_map)

    if overrides is not None:
        override_text = _read_table(directory, overrides, required=False)
        if override_text is not None:
            override_singles, override_ranges = _parse_table(override_text)
            resolved.update(override_ranges)
            resolved.update(override_singles)
            if len(resolved) > _MAX_CHARSET_ENTRIES:
                raise DecoderError("charset table is implausibly large")

    compound_by_char: dict[str, str] = {}
    if compounds is not None:
        compound_text = _read_table(directory, compounds, required=False)
        if compound_text is not None:
            compound_singles, compound_ranges = _parse_table(compound_text)
            for code, value in {**compound_ranges, **compound_singles}.items():
                character = resolved.get(code, chr(code))
                compound_by_char[character] = value
                if len(compound_by_char) > _MAX_CHARSET_ENTRIES:
                    raise DecoderError("compound table is implausibly large")

    return Tables(
        charset=MappingProxyType(resolved),
        compounds=MappingProxyType(compound_by_char),
    )


def _read_table(directory: Path, name: str, *, required: bool) -> str | None:
    try:
        loaded = _read_resource(
            directory,
            name,
            "table",
            required=required,
            max_bytes=_MAX_TABLE_RESOURCE_BYTES,
        )
    except ProfileError as exc:
        raise DecoderError(str(exc)) from exc
    if loaded is None:
        return None
    _path, data = loaded
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DecoderError(f"charset table {name!r} is not UTF-8") from exc


def load_profile_decoder(profile_dir: str | Path, decoder_file: str) -> ProfileDecoder:
    """Import ``profile_dir/decoder_file`` and expose its pure ``decode`` function.

    The module is loaded under a name derived from the profile directory so two
    profiles' decoders never collide in ``sys.modules``. A module without a
    callable ``decode`` is refused at load, not at first line.
    """
    directory = Path(profile_dir)
    try:
        loaded = _read_resource(
            directory,
            decoder_file,
            "profile decoder",
            max_bytes=_MAX_PROFILE_DECODER_BYTES,
        )
    except ProfileError as exc:
        raise DecoderError(str(exc)) from exc
    assert loaded is not None
    path, source = loaded

    safe_stem = re.sub(r"[^a-zA-Z0-9_]", "_", path.stem)
    module_name = f"beehook._profile_decoder_{directory.name}_{safe_stem}"
    module = ModuleType(module_name)
    module.__file__ = os.fspath(path)
    module.__package__ = "beehook"
    code = compile(source, os.fspath(path), "exec")
    exec(code, module.__dict__)

    fn = getattr(module, "decode", None)
    if not callable(fn):
        raise DecoderError(
            f"profile decoder {decoder_file!r} must define a callable decode(...)"
        )
    return ProfileDecoder(decoder_file, cast(DecodeFn, fn))
