"""Egress frame-assembly contract tests (Card 4).

``egress.line_frame`` turns a committed :class:`~beehook.model.DecodedLine`
(plus optional native geometry) into the Agent-compatible WebSocket JSON frame
described in ``docs/coordinate-contract.md``:

* stable base keys ``{process_path, id, sentence, type: "copyText"}``,
* one additive top-level ``beehook`` object (``{v, seq, geometry?}``),
* the forced-bypass ``gsm_overlay_coords_v1`` value at top-level
  ``dict_from_ocr`` when geometry is present and serializes.

A geometry serialization failure appends a diagnostic and still emits the base
text line with neither geometry key.
"""

from __future__ import annotations

import json

import pytest
import beehook.egress as egress

from beehook.clock import FakeClock
from beehook.egress import CoordinateTier, line_frame
from beehook.geometry import SourceSpace, native_geometry
from beehook.model import DecodedLine, GlyphMeasurement, StreamId


def _line(text: str = "【Ａキタ。】", seq: int = 1) -> DecodedLine:
    clock = FakeClock()
    return DecodedLine(
        seq=seq,
        stream=StreamId("dialogue", "Game.exe+0x20"),
        text=text,
        encoding="cp932",
        t_first_ms=clock.now_ms(),
        t_commit_ms=clock.now_ms(),
    )


def _geometry():
    return native_geometry(
        sentence="【Ａキタ。】",
        glyphs=(
            GlyphMeasurement(engine_index=2, x=100, y=200, width=20, height=30, text="Ａ"),
            GlyphMeasurement(engine_index=3, x=120, y=200, width=40, height=30, text="キタ"),
            GlyphMeasurement(engine_index=4, x=160, y=200, width=20, height=30, text="。"),
        ),
        space=SourceSpace(width=1280, height=720),
        integration_id="mages-steins-gate-steam",
    )


# --- base envelope (text-only, no geometry) ---------------------------------


def test_text_only_frame_has_exact_base_keys() -> None:
    result = line_frame(process_path="D:\\games\\Game.exe", line=_line())
    frame = result.frame
    assert frame["process_path"] == "D:\\games\\Game.exe"
    assert frame["id"] == "Game.exe"
    assert frame["sentence"] == "【Ａキタ。】"
    assert frame["type"] == "copyText"


def test_text_only_frame_omits_geometry_keys() -> None:
    result = line_frame(process_path="D:\\games\\Game.exe", line=_line())
    assert "dict_from_ocr" not in result.frame
    assert "geometry" not in result.frame["beehook"]
    assert result.tier is CoordinateTier.TEXT_ONLY
    assert result.diagnostics == ()


def test_beehook_object_carries_version_and_seq() -> None:
    result = line_frame(process_path="D:\\games\\Game.exe", line=_line(seq=7))
    assert result.frame["beehook"]["v"] == 1
    assert result.frame["beehook"]["seq"] == 7


def test_id_derives_from_windows_basename() -> None:
    result = line_frame(process_path="D:\\a\\b\\Steins.exe", line=_line())
    assert result.frame["id"] == "Steins.exe"


def test_id_derives_from_posix_basename() -> None:
    result = line_frame(process_path="/opt/games/Game.exe", line=_line())
    assert result.frame["id"] == "Game.exe"


# --- geometry-present frame (both keys) -------------------------------------


def test_geometry_frame_carries_both_top_level_dict_from_ocr_and_native() -> None:
    result = line_frame(
        process_path="D:\\games\\Game.exe", line=_line(), geometry=_geometry()
    )
    frame = result.frame
    assert result.tier is CoordinateTier.NATIVE_AND_OVERLAY
    # Forced-bypass compatibility value at the exact top-level slot GSM reads.
    assert frame["dict_from_ocr"]["schema"] == "gsm_overlay_coords_v1"
    assert frame["dict_from_ocr"]["bypass_ocr"] is True
    # Lossless native geometry nested under beehook.
    assert frame["beehook"]["geometry"]["schema"] == "gsm_text_geometry_v1"
    # Base keys are unchanged; sentence stays authoritative.
    assert frame["sentence"] == "【Ａキタ。】"
    assert frame["type"] == "copyText"
    assert result.diagnostics == ()


def test_geometry_frame_is_json_serializable_and_stable_prefix() -> None:
    result = line_frame(
        process_path="D:\\games\\Game.exe", line=_line(), geometry=_geometry()
    )
    text = json.dumps(result.frame, ensure_ascii=False)
    reparsed = json.loads(text)
    # The stable compatibility prefix a four-field consumer keys on.
    for key in ("process_path", "id", "sentence", "type"):
        assert key in reparsed


class _BrokenGeometry:
    """A geometry-shaped object whose serialization raises."""


def test_geometry_serialization_failure_emits_diagnostic_but_sends_base_line() -> None:
    result = line_frame(
        process_path="D:\\games\\Game.exe",
        line=_line(),
        geometry=_BrokenGeometry(),  # type: ignore[arg-type]
    )
    # Text line still delivered, with neither geometry key.
    assert result.frame["sentence"] == "【Ａキタ。】"
    assert "dict_from_ocr" not in result.frame
    assert "geometry" not in result.frame["beehook"]
    assert result.tier is CoordinateTier.TEXT_ONLY
    # Exactly one diagnostic identifying the failure, no secrets/addresses.
    assert len(result.diagnostics) == 1
    diagnostic = result.diagnostics[0]
    assert diagnostic.level == "warn"
    assert diagnostic.code == "geometry-serialize"
    assert diagnostic.hook_id == "dialogue"


def test_stale_geometry_for_another_sentence_degrades_to_text_only() -> None:
    result = line_frame(
        process_path="D:\\games\\Game.exe",
        line=_line("different text"),
        geometry=_geometry(),
    )

    assert result.frame["sentence"] == "different text"
    assert "dict_from_ocr" not in result.frame
    assert result.tier is CoordinateTier.TEXT_ONLY
    assert result.diagnostics[0].code == "geometry-mismatch"


def test_text_only_frame_over_message_ceiling_is_rejected_deterministically() -> None:
    text = "\0" * (1_048_576 // 2)
    with pytest.raises(ValueError, match="1,048,576"):
        line_frame(process_path="D:\\games\\Game.exe", line=_line(text))


def test_geometry_over_message_ceiling_degrades_to_text_only() -> None:
    from beehook.geometry import MAX_GLYPHS
    from beehook.gsm_compat import native_geometry_payload
    from tests.contract import validate_native_geometry

    glyph_text = "\U0001f600" * 16  # exactly 32 JavaScript UTF-16 code units
    geometry = native_geometry(
        sentence="line",
        glyphs=tuple(
            GlyphMeasurement(
                engine_index=index,
                x=-30000,
                y=-30000 + (index % 2) * 13,
                width=4096,
                height=1,
                text=glyph_text,
            )
            for index in range(MAX_GLYPHS)
        ),
        space=SourceSpace(width=16384, height=16384),
        integration_id="\U0001f600" * 64,  # exactly 128 UTF-16 units
    )
    assert len(geometry.lines) == MAX_GLYPHS
    validate_native_geometry(native_geometry_payload(geometry))

    result = line_frame(
        process_path="D:\\games\\Game.exe",
        line=_line("line"),
        geometry=geometry,
    )
    payload = json.dumps(
        result.frame,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")

    assert len(payload) <= egress.MAX_WEBSOCKET_MESSAGE_BYTES
    assert result.frame["sentence"] == "line"
    assert "dict_from_ocr" not in result.frame
    assert "geometry" not in result.frame["beehook"]
    assert result.tier is CoordinateTier.TEXT_ONLY
    assert len(result.diagnostics) == 1
    assert result.diagnostics[0].code == "geometry-frame-too-large"
