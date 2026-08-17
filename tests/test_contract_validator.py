"""Executable contract validators mirroring GSM's public interface.

These validators are the acceptance gate for Card 3: they accept the frozen
golden payloads and reject a payload with any missing trust marker, dimension,
line/word box, or malformed field. They are dependency-free (the beehook core
installs with no third-party packages) and implemented independently from the
GPL consumer — they encode only the public field contract in
``docs/coordinate-contract.md``.

They mirror, but are not, GSM's own check: GSM's forced-bypass trust check is
all-or-nothing over schema, ``bypass_ocr``, producer kind/version, and a
non-empty ``integrationId``; usable projection additionally needs positive
source dimensions and valid line/word rectangles.
"""

from __future__ import annotations

from tests.contract import (
    ContractError,
    validate_native_geometry,
    validate_overlay_coords,
)

from beehook.geometry import SourceSpace, native_geometry
from beehook.gsm_compat import native_geometry_payload, overlay_coords_payload
from beehook.model import GlyphMeasurement

import pytest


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


# --- happy path: golden output is accepted ----------------------------------


def test_validator_accepts_golden_native() -> None:
    validate_native_geometry(native_geometry_payload(_geometry()))  # no raise


def test_validator_accepts_golden_overlay() -> None:
    validate_overlay_coords(overlay_coords_payload(_geometry()))  # no raise


# --- overlay: each trust marker removed in turn is rejected ------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("bypass_ocr"),
        lambda p: p.__setitem__("bypass_ocr", False),
        lambda p: p.pop("producer"),
        lambda p: p["producer"].pop("kind"),
        lambda p: p["producer"].__setitem__("kind", "ocr"),
        lambda p: p["producer"].__setitem__("version", 2),
        lambda p: p["producer"].__setitem__("integrationId", ""),
        lambda p: p.pop("schema"),
        lambda p: p["coordinate_space"].__setitem__("mode", "screen"),
        lambda p: p["coordinate_space"].__setitem__("source_width", 0),
        lambda p: p["coordinate_space"].pop("source_height"),
    ],
)
def test_validator_rejects_missing_overlay_trust_marker(mutate) -> None:
    payload = overlay_coords_payload(_geometry())
    mutate(payload)
    with pytest.raises(ContractError):
        validate_overlay_coords(payload)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["lines"][0].__setitem__("text", ""),
        lambda p: p["lines"][0].__setitem__("words", []),
        lambda p: p["lines"][0]["words"][0].pop("bounding_rect"),
        lambda p: p["lines"][0]["words"][0].__setitem__("text", ""),
        lambda p: p["lines"][0]["bounding_rect"].pop("x3"),
        lambda p: p.__setitem__("lines", []),
    ],
)
def test_validator_rejects_missing_overlay_line_or_word_box(mutate) -> None:
    payload = overlay_coords_payload(_geometry())
    mutate(payload)
    with pytest.raises(ContractError):
        validate_overlay_coords(payload)


# --- native: trust markers / dimensions -------------------------------------


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.pop("schema"),
        lambda p: p["producer"].__setitem__("kind", "ocr"),
        lambda p: p["producer"].__setitem__("integrationId", ""),
        lambda p: p["coordinateSpace"].__setitem__("width", 0),
        lambda p: p["coordinateSpace"].__setitem__("kind", "screen-pixels"),
        lambda p: p["glyphs"][0].pop("engineIndex"),
        lambda p: p["glyphs"][0].__setitem__("engineIndex", 2000),
        lambda p: p["glyphs"][0].__setitem__("width", 0),
        lambda p: p["bounds"].__setitem__("width", 16385),
        lambda p: p["lines"][0]["bounds"].__setitem__("height", 16385),
        lambda p: p["lines"][0].pop("glyphEnd"),
    ],
)
def test_validator_rejects_bad_native(mutate) -> None:
    payload = native_geometry_payload(_geometry())
    mutate(payload)
    with pytest.raises(ContractError):
        validate_native_geometry(payload)


def test_validator_uses_javascript_utf16_units_for_bounded_strings() -> None:
    payload = native_geometry_payload(_geometry())
    payload["glyphs"][0]["text"] = "\U0001f600" * 16
    payload["producer"]["integrationId"] = "\U0001f600" * 64
    validate_native_geometry(payload)

    payload["glyphs"][0]["text"] = "\U0001f600" * 17
    with pytest.raises(ContractError, match="UTF-16|32"):
        validate_native_geometry(payload)

    payload = native_geometry_payload(_geometry())
    payload["producer"]["integrationId"] = "\U0001f600" * 65
    with pytest.raises(ContractError, match="UTF-16|128"):
        validate_native_geometry(payload)


def test_validator_rejects_derived_rectangle_corners_outside_the_pinned_bound() -> None:
    payload = overlay_coords_payload(_geometry())
    rect = payload["lines"][0]["words"][0]["bounding_rect"]
    rect.update(
        {
            "x1": 32768,
            "x2": 32769,
            "x3": 32769,
            "x4": 32768,
        }
    )

    with pytest.raises(ContractError, match="32768"):
        validate_overlay_coords(payload)
