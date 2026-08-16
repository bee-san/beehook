"""SC3 walk for the MAGES STEINS;GATE profile decoder.

Exercised through the real profile ``decoder.py`` and a small synthetic charset
(the readable ``' ABCDE'`` pattern the upstream decoder tests use) so the walk's
control/ruby/compound semantics are tested without the 2895-entry table. The
authoritative code and control semantics are documented in
``docs/mages-ocrless-hook-analysis.md`` Part 1 and ``plans/beehook.md`` M8.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from beehook.decode import DecodeContext, Tables, load_charset_tables, load_profile_decoder
from tests.conftest import PROFILE_ROOT

PROFILE_DIR = PROFILE_ROOT / "mages-steins-gate-steam"

# Synthetic slots that stand in for the real charset during unit tests.
_A, _B, _C, _D, _E = 0x0001, 0x0002, 0x0003, 0x0004, 0x0005
_SPACE_GLYPH = 0x0000
_COMPOUND = 0x0100  # a glyph slot whose character expands via the compound map

# Runtime control codes: high bit set, id in the low byte.
def _ctrl(cid: int) -> int:
    return 0x8000 | cid


SPEAKER_START = _ctrl(0x01)
SPEAKER_END = _ctrl(0x02)
RUBY_START = _ctrl(0x09)
RUBY_TEXT = _ctrl(0x0A)
RUBY_END = _ctrl(0x0B)
SPACE_CTRL = _ctrl(0x00)
SET_FONT_SIZE = _ctrl(0x0C)  # takes a 2-byte argument that must be skipped
LINE_END = _ctrl(0x03)  # trailing 0x8003, consumed and ignored


def _codes(*values: int) -> bytes:
    return struct.pack(f"<{len(values)}H", *values)


@pytest.fixture
def tables(tmp_path: Path) -> Tables:
    (tmp_path / "charset.txt").write_text(
        "\n".join(
            [
                "0000= ",
                "0001=A",
                "0002=B",
                "0003=C",
                "0004=D",
                "0005=E",
                "0100=@",  # placeholder character, remapped by the compound map
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "compound.map").write_text("[0100]=CD\n", encoding="utf-8")
    return load_charset_tables(tmp_path, overrides=None, compounds="compound.map")


@pytest.fixture
def decoder():
    return load_profile_decoder(PROFILE_DIR, "decoder.py")


def _ctx() -> DecodeContext:
    return DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py")


def test_plain_glyphs_decode_to_a_sentence(decoder, tables: Tables) -> None:
    result = decoder.decode(_codes(_A, _B, _C, LINE_END), tables, _ctx())
    assert result.text == "ABC"


def test_glyph_text_is_keyed_on_engine_index_skipping_controls(decoder, tables: Tables) -> None:
    # Speaker-start control occupies engine index 0; the glyph A is at index 1.
    result = decoder.decode(_codes(SPEAKER_START, _A, SPEAKER_END), tables, _ctx())
    assert result.text == "【A】"
    # Controls get no glyph entry; the single glyph carries its true engine index.
    indices = {g.engine_index: g.text for g in result.glyph_text}
    assert indices == {1: "A"}


def test_speaker_end_without_start_emits_nothing(decoder, tables: Tables) -> None:
    result = decoder.decode(_codes(SPEAKER_END, _A), tables, _ctx())
    assert result.text == "A"


def test_ruby_keeps_base_text_and_suppresses_the_reading(decoder, tables: Tables) -> None:
    # ruby start -> base (A) -> ruby text start -> reading (B) -> ruby end -> C
    codes = _codes(RUBY_START, _A, RUBY_TEXT, _B, RUBY_END, _C)
    result = decoder.decode(codes, tables, _ctx())
    assert result.text == "AC"
    assert "B" not in result.text


def test_space_control_is_suppressed_inside_a_ruby_reading(decoder, tables: Tables) -> None:
    codes = _codes(RUBY_START, _A, RUBY_TEXT, _B, SPACE_CTRL, _C, RUBY_END)
    result = decoder.decode(codes, tables, _ctx())
    # The space inside the reading is dropped; base A survives, reading BC dropped.
    assert result.text == "A"


def test_space_control_outside_ruby_emits_a_space(decoder, tables: Tables) -> None:
    result = decoder.decode(_codes(_A, SPACE_CTRL, _B), tables, _ctx())
    assert result.text == "A B"


def test_compound_code_expands_by_character(decoder, tables: Tables) -> None:
    result = decoder.decode(_codes(_A, _COMPOUND, _E), tables, _ctx())
    assert result.text == "ACDE"
    # The compound glyph carries its full expansion at its own engine index.
    by_index = {g.engine_index: g.text for g in result.glyph_text}
    assert by_index[1] == "CD"


def test_argument_taking_control_skips_its_two_byte_argument(decoder, tables: Tables) -> None:
    # SetFontSize consumes the following code entry as its argument, not a glyph.
    result = decoder.decode(_codes(_A, SET_FONT_SIZE, _B, _C), tables, _ctx())
    # _B is the skipped argument; only A and C are text.
    assert result.text == "AC"


def test_unknown_glyph_index_raises_naming_nothing_sensitive(decoder, tables: Tables) -> None:
    with pytest.raises(ValueError) as raised:
        decoder.decode(_codes(_A, 0x7FFE), tables, _ctx())
    assert "0x7ffe" in str(raised.value).lower()


def test_trailing_line_end_control_is_ignored(decoder, tables: Tables) -> None:
    assert decoder.decode(_codes(_A, LINE_END), tables, _ctx()).text == "A"


def test_odd_length_payload_is_refused(decoder, tables: Tables) -> None:
    with pytest.raises(ValueError, match="even|uint16|length"):
        decoder.decode(b"\x01", tables, _ctx())
