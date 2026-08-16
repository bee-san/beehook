"""Host-side ``decoder:`` dispatch: import a profile decoder and call it.

The plan (Part 8, M8) specifies one pure host-side function per profile —
``decode(payload, tables, ctx) -> Decoded`` — selected by the encoding label
``decoder:<file>``. ``decode.py`` resolves the label, parses the profile's
charset / override / compound tables once, imports the module, and calls it.
A raised exception costs one line and a counted diagnostic, never a crash.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from beehook.decode import (
    DecodeContext,
    Decoder,
    ProfileDecoder,
    Tables,
    load_charset_tables,
    load_profile_decoder,
)
from beehook.model import CapturedEvent, Decoded, GlyphMeasurement, StreamId


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8")


def _charset_dir(tmp_path: Path) -> Path:
    # Synthetic 7-entry table (' ABCDE') plus one PUA slot for the compound case,
    # exactly the readable pattern the upstream decoder tests use.
    _write(tmp_path, "charset.txt", "\n".join(
        [
            "0000= ",
            "0001=A",
            "0002=B",
            "0003=C",
            "0004=D",
            "0005=E",
            "E000=?",  # overridden below
        ]
    ) + "\n")
    _write(tmp_path, "overrides.txt", "E000=Z\n")
    _write(tmp_path, "compound.map", "[E000]=CD\n[E001-E002]=X\n")
    return tmp_path


def test_load_charset_tables_parses_indices_ranges_and_overrides(tmp_path: Path) -> None:
    tables = load_charset_tables(_charset_dir(tmp_path))

    assert isinstance(tables, Tables)
    assert tables.charset[0x0001] == "A"
    assert tables.charset[0x0000] == " "
    # An override replaces the flat-table character for that slot.
    assert tables.charset[0xE000] == "Z"
    # Compound expansion is keyed by CHARACTER (post charset lookup), and ranges
    # expand to one entry per code point.
    assert tables.compounds["Z"] == "CD"
    assert tables.compounds["\ue001"] == "X"
    assert tables.compounds["\ue002"] == "X"


def test_load_profile_decoder_imports_and_calls_the_pure_function(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "decoder.py",
        "from beehook.model import Decoded\n"
        "def decode(payload, tables, ctx):\n"
        "    return Decoded(text=payload.decode('ascii'))\n",
    )
    decoder = load_profile_decoder(tmp_path, "decoder.py")

    assert isinstance(decoder, ProfileDecoder)
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py")
    result = decoder.decode(b"hello", Tables(), ctx)
    assert isinstance(result, Decoded)
    assert result.text == "hello"


def test_decoder_dispatches_decoder_encoding_through_the_profile(tmp_path: Path) -> None:
    _write(tmp_path, "charset.txt", "0001=A\n")
    _write(
        tmp_path,
        "decoder.py",
        "from beehook.model import Decoded\n"
        "def decode(payload, tables, ctx):\n"
        "    return Decoded(text=tables.charset[payload[0]])\n",
    )
    captured = CapturedEvent(
        StreamId("dialogue"), b"\x01", "decoder:decoder.py", 0.0
    )
    result = Decoder(profile_dir=tmp_path).decode(captured)
    assert result is not None
    assert result.text == "A"


def test_decoder_encoding_requires_profile_context() -> None:
    captured = CapturedEvent(
        StreamId("dialogue"), b"\x01", "decoder:decoder.py", 0.0
    )
    with pytest.raises(ValueError, match="profile"):
        Decoder().decode(captured)


def test_profile_decoder_missing_decode_function_is_refused(tmp_path: Path) -> None:
    _write(tmp_path, "decoder.py", "x = 1\n")
    with pytest.raises(ValueError, match="decode"):
        load_profile_decoder(tmp_path, "decoder.py")


def test_profile_decoder_result_type_is_enforced(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "decoder.py",
        "def decode(payload, tables, ctx):\n    return 'not a Decoded'\n",
    )
    decoder = load_profile_decoder(tmp_path, "decoder.py")
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py")
    with pytest.raises(TypeError, match="Decoded"):
        decoder.decode(b"x", Tables(), ctx)


def test_profile_decoder_path_cannot_escape_the_profile(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_decoder.py"
    _write(outside.parent, outside.name, "def decode(payload, tables, ctx):\n    return None\n")
    with pytest.raises(ValueError, match="path|profile|symlink"):
        load_profile_decoder(tmp_path, "../outside_decoder.py")


def test_profile_decoder_symlink_is_refused(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_decoder.py"
    _write(outside.parent, outside.name, "def decode(payload, tables, ctx):\n    return None\n")
    (tmp_path / "decoder.py").symlink_to(outside)
    with pytest.raises(ValueError, match="path|profile|symlink"):
        load_profile_decoder(tmp_path, "decoder.py")


def test_aggregate_charset_range_expansion_is_bounded(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "charset.txt",
        "[000000-0fffff]=A\n[100000-100000]=B\n",
    )
    with pytest.raises(ValueError, match="large|range|entries"):
        load_charset_tables(tmp_path, overrides=None, compounds=None)


def test_decode_context_carries_geometry_entries() -> None:
    glyphs = (GlyphMeasurement(engine_index=0, x=1, y=2, width=3, height=4),)
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py", glyphs=glyphs)
    assert ctx.glyphs == glyphs
    # Default is no geometry.
    assert DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py").glyphs == ()
