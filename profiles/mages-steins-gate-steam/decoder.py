"""MAGES/SC3 host-side decoder for STEINS;GATE (Steam, 32-bit).

Pure, host-side (D19/D20): imported by ``beehook.decode`` and called on bytes
that have already been read and validated. No I/O, no target access, no Frida.
A raised exception costs one line and a counted diagnostic upstream, never a
crashed game.

Payload is the ``codes-u16le`` array the reader snapshots: a little-endian
``uint16`` per engine glyph slot. The runtime convention (documented in
``docs/mages-ocrless-hook-analysis.md`` Part 1 and ``plans/beehook.md`` M8):

* ``code & 0x8000 == 0`` -> a glyph; the value is a bare index into the charset.
* ``code & 0x8000 != 0`` -> a control; the control id is ``code & 0xff``.

Controls acted on:

===== ================= ==============================================
 id    name              effect on the authoritative sentence
===== ================= ==============================================
 0x00  space             emit ' ' (suppressed inside a ruby reading)
 0x01  speaker start     emit 【, set in-speaker
 0x02  speaker end       emit 】 if in-speaker
 0x09  ruby start        clear in-ruby-reading — base text follows
 0x0a  ruby text start   set in-ruby-reading — reading follows, dropped
 0x0b  ruby end          clear in-ruby-reading
===== ================= ==============================================

The argument-taking controls ``0x0c`` (SetFontSize), ``0x11`` (SetTopMargin)
and ``0x12`` (SetLeftMargin) each consume the FOLLOWING code entry as a two-byte
argument, which must be skipped rather than decoded as a glyph. Every other
control — including the trailing ``0x8003`` line-end marker — is consumed and
ignored.

Per-glyph text is keyed on the ENGINE glyph index (never a Python string index):
compounds expand one code to several characters and ruby suppresses readings, so
the character<->glyph mapping breaks in both directions. Controls receive no
glyph entry (they get no rectangle downstream), so 【 and 】 live in the sentence
and never receive an invented box.
"""

from __future__ import annotations

from beehook.model import Decoded, GlyphMeasurement

_CONTROL_BIT = 0x8000
_GLYPH_INDEX_MASK = 0x7FFF
_CONTROL_ID_MASK = 0x00FF

# Controls whose id is followed by a two-byte argument to skip.
_ARGUMENT_CONTROLS = frozenset({0x0C, 0x11, 0x12})

# Control ids with a sentence effect.
_SPACE = 0x00
_SPEAKER_START = 0x01
_SPEAKER_END = 0x02
_RUBY_START = 0x09
_RUBY_TEXT_START = 0x0A
_RUBY_END = 0x0B


def decode(payload: bytes, tables, ctx) -> Decoded:  # noqa: ANN001 - profile ABI
    if len(payload) % 2 != 0:
        raise ValueError("SC3 code payload length must be an even number of bytes (uint16)")

    codes = [
        payload[i] | (payload[i + 1] << 8) for i in range(0, len(payload), 2)
    ]

    charset = tables.charset
    compounds = tables.compounds

    pieces: list[str] = []
    glyphs: list[GlyphMeasurement] = []
    in_speaker = False
    in_ruby_reading = False

    index = 0
    total = len(codes)
    while index < total:
        code = codes[index]
        engine_index = index

        if code & _CONTROL_BIT:
            control_id = code & _CONTROL_ID_MASK
            if control_id in _ARGUMENT_CONTROLS:
                # Skip this control's two-byte argument (the next code entry).
                index += 2
                continue
            if control_id == _SPACE:
                if not in_ruby_reading:
                    pieces.append(" ")
            elif control_id == _SPEAKER_START:
                pieces.append("\u3010")  # 【
                in_speaker = True
            elif control_id == _SPEAKER_END:
                if in_speaker:
                    pieces.append("\u3011")  # 】
                    in_speaker = False
            elif control_id == _RUBY_START:
                in_ruby_reading = False
            elif control_id == _RUBY_TEXT_START:
                in_ruby_reading = True
            elif control_id == _RUBY_END:
                in_ruby_reading = False
            # Any other control (incl. the trailing 0x8003) is consumed silently.
            index += 1
            continue

        # A glyph. Resolve the bare runtime index through the charset, then apply
        # compound expansion by CHARACTER.
        glyph_index = code & _GLYPH_INDEX_MASK
        character = charset.get(glyph_index)
        if character is None:
            raise ValueError(
                f"SC3 glyph index 0x{glyph_index:04x} is outside the charset table"
            )
        expanded = compounds.get(character, character)

        if in_ruby_reading:
            # Reading text is measured/positioned by the engine but never joins
            # the authoritative sentence; it still gets no text entry here.
            index += 1
            continue

        pieces.append(expanded)
        glyphs.append(
            GlyphMeasurement(engine_index=engine_index, x=0, y=0, width=0, height=0, text=expanded)
        )
        index += 1

    return Decoded(text="".join(pieces), glyph_text=tuple(glyphs))
