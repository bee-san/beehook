"""Wire-casing contract tests for the sole GSM/OwOCR serialization module.

``gsm_compat.py`` is the ONLY place that knows the exact field spellings of
``gsm_text_geometry_v1`` (native) and ``gsm_overlay_coords_v1`` (compatibility).
These tests pin its output against the frozen golden fixtures in
``docs/fixtures/`` and against the compatibility rules in
``docs/coordinate-contract.md``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from beehook.geometry import SourceSpace, native_geometry
from beehook.gsm_compat import (
    native_geometry_payload,
    overlay_coords_payload,
)
from beehook.model import GlyphMeasurement

FIXTURES = Path(__file__).resolve().parent.parent / "docs" / "fixtures"


def _golden_glyphs() -> tuple[GlyphMeasurement, ...]:
    return (
        GlyphMeasurement(engine_index=2, x=100, y=200, width=20, height=30, text="Ａ"),
        GlyphMeasurement(engine_index=3, x=120, y=200, width=40, height=30, text="キタ"),
        GlyphMeasurement(engine_index=4, x=160, y=200, width=20, height=30, text="。"),
    )


def _golden_geometry():
    return native_geometry(
        sentence="【Ａキタ。】",
        glyphs=_golden_glyphs(),
        space=SourceSpace(width=1280, height=720),
        integration_id="mages-steins-gate-steam",
    )


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


# --- native gsm_text_geometry_v1 --------------------------------------------


def test_native_payload_equals_golden_fixture() -> None:
    payload = native_geometry_payload(_golden_geometry())
    assert payload == _load("gsm-text-geometry-v1.json")


def test_native_payload_uses_exact_camelcase_spellings() -> None:
    payload = native_geometry_payload(_golden_geometry())
    assert payload["schema"] == "gsm_text_geometry_v1"
    assert set(payload["coordinateSpace"]) == {"kind", "width", "height"}
    assert payload["coordinateSpace"]["kind"] == "engine-logical"
    assert set(payload["lines"][0]) == {"bounds", "glyphStart", "glyphEnd"}
    assert set(payload["glyphs"][0]) == {"engineIndex", "text", "x", "y", "width", "height"}
    # No `exact` field exists in the current contract.
    assert "exact" not in payload
    assert "exact" not in payload["lines"][0]


def test_native_lines_have_no_text() -> None:
    payload = native_geometry_payload(_golden_geometry())
    assert "text" not in payload["lines"][0]


# --- compatibility gsm_overlay_coords_v1 ------------------------------------


def test_overlay_payload_equals_golden_fixture() -> None:
    payload = overlay_coords_payload(_golden_geometry())
    assert payload == _load("gsm-overlay-coords-v1.json")


def test_overlay_rectangles_are_four_clockwise_corners() -> None:
    payload = overlay_coords_payload(_golden_geometry())
    rect = payload["lines"][0]["bounding_rect"]
    # top-left, top-right, bottom-right, bottom-left
    assert (rect["x1"], rect["y1"]) == (100, 200)
    assert (rect["x2"], rect["y2"]) == (180, 200)
    assert (rect["x3"], rect["y3"]) == (180, 230)
    assert (rect["x4"], rect["y4"]) == (100, 230)


def test_overlay_line_text_is_glyph_concatenation_not_the_sentence() -> None:
    payload = overlay_coords_payload(_golden_geometry())
    # The authoritative sentence has speaker brackets; the overlay line text is
    # the concatenation of visible glyph texts and never manufactured to match.
    assert payload["lines"][0]["text"] == "Ａキタ。"


def test_overlay_words_come_from_exact_glyphs_when_present() -> None:
    payload = overlay_coords_payload(_golden_geometry())
    words = payload["lines"][0]["words"]
    assert [w["text"] for w in words] == ["Ａ", "キタ", "。"]
    assert all("bounding_rect" in w for w in words)


def test_overlay_trust_markers_present() -> None:
    payload = overlay_coords_payload(_golden_geometry())
    assert payload["coordinate_space"]["mode"] == "source_content"
    assert payload["coordinate_space"]["source_width"] == 1280
    assert payload["coordinate_space"]["source_height"] == 720
    assert payload["producer"] == {
        "kind": "engine-hook",
        "version": 1,
        "integrationId": "mages-steins-gate-steam",
    }
    assert payload["bypass_ocr"] is True


# --- line-level-only source (no exact glyph boxes) --------------------------


def test_line_level_source_emits_one_word_equal_to_the_line() -> None:
    # A single glyph standing for a whole measured line: the overlay must still
    # have a non-empty word, and that word equals the line rect/text exactly —
    # never proportionally sliced into fabricated per-character boxes.
    geometry = native_geometry(
        sentence="こんにちは",
        glyphs=(
            GlyphMeasurement(
                engine_index=0, x=10, y=20, width=100, height=24, text="こんにちは"
            ),
        ),
        space=SourceSpace(width=1280, height=720),
        integration_id="p",
    )
    payload = overlay_coords_payload(geometry)
    line = payload["lines"][0]
    assert line["text"] == "こんにちは"
    assert len(line["words"]) == 1
    assert line["words"][0]["text"] == "こんにちは"
    assert line["words"][0]["bounding_rect"] == line["bounding_rect"]


# --- determinism / round-trip ------------------------------------------------


def test_native_and_overlay_are_deterministic() -> None:
    g = _golden_geometry()
    assert native_geometry_payload(g) == native_geometry_payload(g)
    assert overlay_coords_payload(g) == overlay_coords_payload(g)


# --- packaged JSON schemas are loadable at runtime --------------------------


def test_packaged_schemas_load_and_match_payload_schema_names() -> None:
    from beehook.gsm_compat import load_schema

    native_schema = load_schema("gsm_text_geometry_v1")
    overlay_schema = load_schema("gsm_overlay_coords_v1")
    assert native_schema["properties"]["schema"]["const"] == "gsm_text_geometry_v1"
    assert overlay_schema["properties"]["schema"]["const"] == "gsm_overlay_coords_v1"


def test_load_schema_rejects_unknown_name() -> None:
    from beehook.gsm_compat import load_schema

    with pytest.raises(ValueError):
        load_schema("../../etc/passwd")
