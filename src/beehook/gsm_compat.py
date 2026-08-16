"""The single module that knows the GSM/OwOCR wire field casing (Card 3).

Two serializations, both derived from the platform-neutral
:class:`~beehook.geometry.NativeTextGeometry`:

* :func:`native_geometry_payload` → ``gsm_text_geometry_v1`` (the lossless
  native form; emitted under ``beehook.geometry`` in the line frame),
* :func:`overlay_coords_payload` → ``gsm_overlay_coords_v1`` (the forced-bypass
  compatibility form GSM's overlay pipeline reads from top-level
  ``dict_from_ocr``).

Field spellings, corner ordering, trust markers, and the ``bypass_ocr`` flag are
frozen against ``docs/fixtures/*.json`` and ``docs/coordinate-contract.md``. No
GPL implementation code is copied — this is an independent implementation of the
public interface described in that contract.

Estimated/proportional glyph slicing is out of scope: overlay words are either
the exact measured glyph rectangles or, for a line-level-only source, one word
whose rectangle equals the exact line. Boxes are never manufactured to make a
line's text length match the authoritative sentence.
"""

from __future__ import annotations

import json
from importlib import resources

from .geometry import Glyph, Line, NativeTextGeometry, Rect

NATIVE_SCHEMA = "gsm_text_geometry_v1"
OVERLAY_SCHEMA = "gsm_overlay_coords_v1"
_SCHEMA_NAMES = frozenset({NATIVE_SCHEMA, OVERLAY_SCHEMA})


def load_schema(name: str) -> dict:
    """Load one of the packaged JSON Schema documents by schema name.

    ``name`` must be exactly ``gsm_text_geometry_v1`` or ``gsm_overlay_coords_v1``
    (no path components) so a caller can never traverse out of the ``schema``
    package resource directory.
    """
    if name not in _SCHEMA_NAMES:
        raise ValueError(f"unknown schema {name!r}; expected one of {sorted(_SCHEMA_NAMES)}")
    resource = resources.files("beehook").joinpath("schema", f"{name}.json")
    return json.loads(resource.read_text(encoding="utf-8"))


def _bounds_dict(rect: Rect) -> dict:
    x, y, width, height = rect
    return {"x": x, "y": y, "width": width, "height": height}


def native_geometry_payload(geometry: NativeTextGeometry) -> dict:
    """Serialize to the exact ``gsm_text_geometry_v1`` vocabulary.

    ``lines[]`` carry bounds and a half-open glyph range but no text; there is
    no ``exact`` field in the current contract. ``glyphStart``/``glyphEnd`` index
    ``glyphs``, never the authoritative sentence.
    """
    return {
        "schema": NATIVE_SCHEMA,
        "coordinateSpace": {
            "kind": "engine-logical",
            "width": geometry.space.width,
            "height": geometry.space.height,
        },
        "bounds": _bounds_dict(geometry.bounds),
        "lines": [
            {
                "bounds": _bounds_dict(line.bounds),
                "glyphStart": line.glyph_start,
                "glyphEnd": line.glyph_end,
            }
            for line in geometry.lines
        ],
        "glyphs": [
            {
                "engineIndex": glyph.engine_index,
                "text": glyph.text,
                "x": glyph.x,
                "y": glyph.y,
                "width": glyph.width,
                "height": glyph.height,
            }
            for glyph in geometry.glyphs
        ],
        "producer": {
            "kind": geometry.producer_kind,
            "version": geometry.producer_version,
            "integrationId": geometry.integration_id,
        },
    }


def _clockwise_rect(rect: Rect) -> dict:
    """Return an axis-aligned rectangle as four explicit clockwise corners.

    top-left ``(x1,y1)``, top-right ``(x2,y2)``, bottom-right ``(x3,y3)``,
    bottom-left ``(x4,y4)`` — the exact order GSM's overlay projection expects.
    """
    x, y, width, height = rect
    right = x + width
    bottom = y + height
    return {
        "x1": x,
        "y1": y,
        "x2": right,
        "y2": y,
        "x3": right,
        "y3": bottom,
        "x4": x,
        "y4": bottom,
    }


def _line_glyphs(geometry: NativeTextGeometry, line: Line) -> tuple[Glyph, ...]:
    return geometry.glyphs[line.glyph_start : line.glyph_end]


def _word(glyph: Glyph) -> dict:
    return {
        "text": glyph.text,
        "bounding_rect": _clockwise_rect((glyph.x, glyph.y, glyph.width, glyph.height)),
    }


def overlay_coords_payload(geometry: NativeTextGeometry) -> dict:
    """Serialize to the forced-bypass ``gsm_overlay_coords_v1`` compatibility form.

    Every line has non-empty ``text`` (the concatenation of its glyph texts, not
    the authoritative sentence), a clockwise ``bounding_rect``, and non-empty
    ``words``. Words are the exact measured glyph rectangles; a single-glyph
    (line-level) line yields one word equal to the line itself.
    """
    lines_payload = []
    for line in geometry.lines:
        glyphs = _line_glyphs(geometry, line)
        if not glyphs:  # pragma: no cover - native_geometry never emits empty lines
            raise ValueError("overlay line must have at least one glyph")
        text = "".join(glyph.text for glyph in glyphs)
        lines_payload.append(
            {
                "text": text,
                "bounding_rect": _clockwise_rect(line.bounds),
                "words": [_word(glyph) for glyph in glyphs],
            }
        )
    return {
        "schema": OVERLAY_SCHEMA,
        "coordinate_space": {
            "source_width": geometry.space.width,
            "source_height": geometry.space.height,
            "mode": "source_content",
        },
        "lines": lines_payload,
        "producer": {
            "kind": geometry.producer_kind,
            "version": geometry.producer_version,
            "integrationId": geometry.integration_id,
        },
        "bypass_ocr": True,
    }
