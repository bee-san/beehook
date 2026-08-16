"""Golden fixtures conform to both the pinned validator and the shipped schema.

The JSON Schema documents under ``src/beehook/schema/`` are the interop
artifacts; ``tests/contract.py`` is the executable consumer mirror. This test
pins the two golden fixtures against both so a drift in either is caught.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.contract import validate_native_geometry, validate_overlay_coords

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "docs" / "fixtures"
SCHEMA_DIR = REPO / "src" / "beehook" / "schema"


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def test_native_fixture_passes_pinned_validator() -> None:
    validate_native_geometry(_load(FIXTURES / "gsm-text-geometry-v1.json"))


def test_overlay_fixture_passes_pinned_validator() -> None:
    validate_overlay_coords(_load(FIXTURES / "gsm-overlay-coords-v1.json"))


def test_schema_documents_are_valid_json_with_expected_ids() -> None:
    native = _load(SCHEMA_DIR / "gsm_text_geometry_v1.json")
    overlay = _load(SCHEMA_DIR / "gsm_overlay_coords_v1.json")
    assert native["properties"]["schema"]["const"] == "gsm_text_geometry_v1"
    assert overlay["properties"]["schema"]["const"] == "gsm_overlay_coords_v1"
    # The trust markers the consumer requires appear in the schema's required set.
    assert "bypass_ocr" in overlay["required"]
    assert "producer" in overlay["required"] and "producer" in native["required"]


def test_shipped_schema_required_keys_match_the_fixtures() -> None:
    native_schema = _load(SCHEMA_DIR / "gsm_text_geometry_v1.json")
    overlay_schema = _load(SCHEMA_DIR / "gsm_overlay_coords_v1.json")
    native_fixture = _load(FIXTURES / "gsm-text-geometry-v1.json")
    overlay_fixture = _load(FIXTURES / "gsm-overlay-coords-v1.json")
    for key in native_schema["required"]:
        assert key in native_fixture, f"native fixture missing schema-required {key}"
    for key in overlay_schema["required"]:
        assert key in overlay_fixture, f"overlay fixture missing schema-required {key}"
