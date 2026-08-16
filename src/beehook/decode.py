"""Bounded host-side decoding for untrusted capture fragments."""

from __future__ import annotations

import codecs
import importlib.util
import re
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, cast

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
        profile_dir: str | Path | None = None,
    ) -> None:
        if not 1 <= max_fragment_bytes <= 65536 or max_pending_streams < 1:
            raise ValueError("decoder bounds must be positive and fragment bytes <= 65536")
        self._max_fragment_bytes = max_fragment_bytes
        self._max_pending_streams = max_pending_streams
        self._pending: dict[StreamId, tuple[bytes, str]] = {}
        self._profile_dir = Path(profile_dir) if profile_dir is not None else None
        self._profile_decoders: dict[str, tuple[ProfileDecoder, Tables]] = {}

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

    def _decode_profile(self, event: CapturedEvent) -> Decoded:
        if self._profile_dir is None:
            raise ValueError("decoder encoding requires a profile directory")
        decoder_file = event.encoding.removeprefix("decoder:")
        if not decoder_file:
            raise ValueError("decoder encoding must name a profile decoder")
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


class DecoderError(ValueError):
    """A profile decoder module or its tables are malformed or unsafe."""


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


@dataclass(frozen=True, slots=True)
class ProfileDecoder:
    """A loaded profile ``decode`` function, wrapped so its result is validated."""

    name: str
    _fn: DecodeFn

    def decode(self, payload: bytes, tables: Tables, ctx: DecodeContext) -> Decoded:
        result = self._fn(payload, tables, ctx)
        if not isinstance(result, Decoded):
            raise TypeError(
                f"profile decoder {self.name!r} must return a Decoded, got "
                f"{type(result).__name__}"
            )
        return result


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
            value = range_match.group(3)
            entry_count = hi - lo + 1
            if (
                lo > hi
                or entry_count > _MAX_CHARSET_ENTRIES
                or len(singles) + len(bracketed) + entry_count > _MAX_CHARSET_ENTRIES
            ):
                raise DecoderError(f"invalid table range {line!r}")
            for code in range(lo, hi + 1):
                bracketed[code] = value
            continue
        single_bracket = _TBL_SINGLE_RE.match(line)
        if single_bracket:
            if len(singles) + len(bracketed) >= _MAX_CHARSET_ENTRIES:
                raise DecoderError("table has too many entries")
            bracketed[int(single_bracket.group(1), 16)] = single_bracket.group(2)
            continue
        entry = _TBL_ENTRY_RE.match(line)
        if entry is None:
            raise DecoderError(f"malformed table entry {line!r}")
        if len(singles) + len(bracketed) >= _MAX_CHARSET_ENTRIES:
            raise DecoderError("table has too many entries")
        singles[int(entry.group(1), 16)] = entry.group(2)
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

    compound_by_char: dict[str, str] = {}
    if compounds is not None:
        compound_text = _read_table(directory, compounds, required=False)
        if compound_text is not None:
            compound_singles, compound_ranges = _parse_table(compound_text)
            for code, value in {**compound_ranges, **compound_singles}.items():
                character = resolved.get(code, chr(code))
                compound_by_char[character] = value

    return Tables(
        charset=MappingProxyType(resolved),
        compounds=MappingProxyType(compound_by_char),
    )


def _read_table(directory: Path, name: str, *, required: bool) -> str | None:
    if not name or Path(name).name != name:
        raise DecoderError(f"table path {name!r} must be a leaf filename")
    path = directory / name
    if path.is_symlink():
        raise DecoderError(f"table path {name!r} must not be a symlink")
    if not path.is_file():
        if required:
            raise DecoderError(f"charset table {name!r} is missing from {directory}")
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:  # pragma: no cover - filesystem error is environmental
        raise DecoderError(f"cannot read charset table {name!r}: {exc}") from exc


def load_profile_decoder(profile_dir: str | Path, decoder_file: str) -> ProfileDecoder:
    """Import ``profile_dir/decoder_file`` and expose its pure ``decode`` function.

    The module is loaded under a name derived from the profile directory so two
    profiles' decoders never collide in ``sys.modules``. A module without a
    callable ``decode`` is refused at load, not at first line.
    """
    directory = Path(profile_dir)
    if not decoder_file or Path(decoder_file).name != decoder_file:
        raise DecoderError(
            f"profile decoder path {decoder_file!r} must be a leaf filename"
        )
    path = directory / decoder_file
    if path.is_symlink():
        raise DecoderError(
            f"profile decoder path {decoder_file!r} must not be a symlink"
        )
    if not path.is_file():
        raise DecoderError(f"profile decoder {decoder_file!r} is missing from {directory}")

    module_name = f"beehook._profile_decoder_{directory.name}_{Path(decoder_file).stem}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise DecoderError(f"cannot load profile decoder {decoder_file!r}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    fn = getattr(module, "decode", None)
    if not callable(fn):
        raise DecoderError(
            f"profile decoder {decoder_file!r} must define a callable decode(...)"
        )
    return ProfileDecoder(decoder_file, cast(DecodeFn, fn))
