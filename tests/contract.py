"""Independent local consumer contract for beehook's coordinate payloads.

This is a *pinned consumer fixture*: a dependency-free reimplementation of the
public interface a GSM-style consumer requires, derived from the written
contract in ``docs/coordinate-contract.md`` (references [3]/[4]), NOT copied from
GPL implementation code. It exists so beehook's golden output can be validated
against an executable mirror of the consumer, and so a payload missing any trust
marker, dimension, or line/word box is rejected before it ever reaches a real
overlay.

Two entry points:

* :func:`validate_native_geometry` — the lossless ``gsm_text_geometry_v1`` form.
* :func:`validate_overlay_coords` — the forced-bypass ``gsm_overlay_coords_v1``
  compatibility form. Its all-or-nothing trust check mirrors GSM's:
  ``schema`` + ``bypass_ocr is True`` + ``producer.kind == "engine-hook"`` +
  ``producer.version == 1`` + non-empty ``integrationId``; usable projection
  additionally requires ``mode == "source_content"``, positive source
  dimensions, and a valid clockwise rectangle on every line and word.
"""

from __future__ import annotations

from typing import Any

MAX_SPACE_DIMENSION = 16384
MAX_COORDINATE_MAGNITUDE = 32768
MAX_GLYPH_DIMENSION = 4096
MAX_GLYPHS = 2000


class ContractError(ValueError):
    """A payload failed the pinned consumer contract."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _utf16_units(value: str) -> int:
    return sum(2 if ord(character) > 0xFFFF else 1 for character in value)


def _require_nonempty_str(
    obj: dict,
    key: str,
    where: str,
    *,
    max_utf16_units: int | None = None,
) -> str:
    value = obj.get(key)
    _require(isinstance(value, str) and len(value) > 0, f"{where}.{key} must be a non-empty str")
    if max_utf16_units is not None:
        _require(
            _utf16_units(value) <= max_utf16_units,
            f"{where}.{key} exceeds {max_utf16_units} UTF-16 code units",
        )
    return value


def _require_int_in(obj: dict, key: str, lo: int, hi: int, where: str) -> int:
    _require(key in obj, f"{where} is missing {key}")
    value = obj[key]
    _require(_is_int(value), f"{where}.{key} must be an int")
    _require(lo <= value <= hi, f"{where}.{key} must be in {lo}..{hi}, got {value}")
    return value


def _require_producer(payload: dict) -> None:
    producer = payload.get("producer")
    _require(isinstance(producer, dict), "producer must be an object")
    _require(producer.get("kind") == "engine-hook", "producer.kind must be 'engine-hook'")
    _require(producer.get("version") == 1, "producer.version must be 1")
    _require_nonempty_str(
        producer,
        "integrationId",
        "producer",
        max_utf16_units=128,
    )


def _validate_clockwise_rect(rect: Any, where: str) -> None:
    _require(isinstance(rect, dict), f"{where} must be an object")
    for key in ("x1", "y1", "x2", "y2", "x3", "y3", "x4", "y4"):
        _require(key in rect, f"{where} is missing corner {key}")
        _require(_is_int(rect[key]), f"{where}.{key} must be an int")
        _require(
            abs(rect[key]) <= MAX_COORDINATE_MAGNITUDE,
            f"{where}.{key} magnitude exceeds {MAX_COORDINATE_MAGNITUDE}",
        )
    # Axis-aligned clockwise: top edge, right edge, bottom edge, left edge.
    _require(rect["x1"] == rect["x4"] and rect["x2"] == rect["x3"], f"{where} left/right edges misaligned")
    _require(rect["y1"] == rect["y2"] and rect["y3"] == rect["y4"], f"{where} top/bottom edges misaligned")
    _require(rect["x2"] > rect["x1"], f"{where} must have positive width")
    _require(rect["y4"] > rect["y1"], f"{where} must have positive height")


# --- native gsm_text_geometry_v1 --------------------------------------------


def validate_native_geometry(payload: Any) -> None:
    _require(isinstance(payload, dict), "native payload must be an object")
    _require(payload.get("schema") == "gsm_text_geometry_v1", "schema must be gsm_text_geometry_v1")

    space = payload.get("coordinateSpace")
    _require(isinstance(space, dict), "coordinateSpace must be an object")
    _require(space.get("kind") == "engine-logical", "coordinateSpace.kind must be 'engine-logical'")
    _require_int_in(space, "width", 1, MAX_SPACE_DIMENSION, "coordinateSpace")
    _require_int_in(space, "height", 1, MAX_SPACE_DIMENSION, "coordinateSpace")

    _validate_native_bounds(payload.get("bounds"), "bounds")

    glyphs = payload.get("glyphs")
    _require(isinstance(glyphs, list) and len(glyphs) > 0, "glyphs must be a non-empty list")
    _require(len(glyphs) <= MAX_GLYPHS, "glyphs exceeds 2000")
    for i, glyph in enumerate(glyphs):
        where = f"glyphs[{i}]"
        _require(isinstance(glyph, dict), f"{where} must be an object")
        _require_int_in(glyph, "engineIndex", 0, MAX_GLYPHS - 1, where)
        _require_int_in(glyph, "x", -MAX_COORDINATE_MAGNITUDE, MAX_COORDINATE_MAGNITUDE, where)
        _require_int_in(glyph, "y", -MAX_COORDINATE_MAGNITUDE, MAX_COORDINATE_MAGNITUDE, where)
        _require_int_in(glyph, "width", 1, MAX_GLYPH_DIMENSION, where)
        _require_int_in(glyph, "height", 1, MAX_GLYPH_DIMENSION, where)
        _require_nonempty_str(glyph, "text", where, max_utf16_units=32)

    lines = payload.get("lines")
    _require(isinstance(lines, list) and len(lines) > 0, "lines must be a non-empty list")
    _require(len(lines) <= 2000, "lines exceeds 2000")
    for i, line in enumerate(lines):
        where = f"lines[{i}]"
        _require(isinstance(line, dict), f"{where} must be an object")
        _require("text" not in line, f"{where} must not carry text")
        _validate_native_bounds(line.get("bounds"), f"{where}.bounds")
        start = _require_int_in(line, "glyphStart", 0, len(glyphs), where)
        end = _require_int_in(line, "glyphEnd", 0, len(glyphs), where)
        _require(start < end, f"{where} glyphStart must be < glyphEnd (half-open)")

    _require_producer(payload)


def _validate_native_bounds(bounds: Any, where: str) -> None:
    _require(isinstance(bounds, dict), f"{where} must be an object")
    _require_int_in(bounds, "x", -MAX_COORDINATE_MAGNITUDE, MAX_COORDINATE_MAGNITUDE, where)
    _require_int_in(bounds, "y", -MAX_COORDINATE_MAGNITUDE, MAX_COORDINATE_MAGNITUDE, where)
    _require_int_in(bounds, "width", 1, MAX_SPACE_DIMENSION, where)
    _require_int_in(bounds, "height", 1, MAX_SPACE_DIMENSION, where)


# --- compatibility gsm_overlay_coords_v1 ------------------------------------


def validate_overlay_coords(payload: Any) -> None:
    _require(isinstance(payload, dict), "overlay payload must be an object")
    # All-or-nothing forced-bypass trust check.
    _require(payload.get("schema") == "gsm_overlay_coords_v1", "schema must be gsm_overlay_coords_v1")
    _require(payload.get("bypass_ocr") is True, "bypass_ocr must be the boolean true")
    _require_producer(payload)

    space = payload.get("coordinate_space")
    _require(isinstance(space, dict), "coordinate_space must be an object")
    _require(space.get("mode") == "source_content", "coordinate_space.mode must be 'source_content'")
    _require_int_in(space, "source_width", 1, MAX_SPACE_DIMENSION, "coordinate_space")
    _require_int_in(space, "source_height", 1, MAX_SPACE_DIMENSION, "coordinate_space")

    lines = payload.get("lines")
    _require(isinstance(lines, list) and len(lines) > 0, "lines must be a non-empty list")
    for i, line in enumerate(lines):
        where = f"lines[{i}]"
        _require(isinstance(line, dict), f"{where} must be an object")
        _require_nonempty_str(line, "text", where)
        _validate_clockwise_rect(line.get("bounding_rect"), f"{where}.bounding_rect")
        words = line.get("words")
        _require(isinstance(words, list) and len(words) > 0, f"{where}.words must be a non-empty list")
        for j, word in enumerate(words):
            wwhere = f"{where}.words[{j}]"
            _require(isinstance(word, dict), f"{wwhere} must be an object")
            _require_nonempty_str(word, "text", wwhere)
            _validate_clockwise_rect(word.get("bounding_rect"), f"{wwhere}.bounding_rect")
