"""Debug-overlay artifacts prove transforms stay in logical source space.

Two client sizes — one native (client == logical source) and one non-native
(a scaled client that still projects into the SAME logical source) — must
produce geometry whose rectangles are identical in logical space, and a
renderable SVG artifact per size for visual inspection. The renderer draws in
logical source coordinates only; it never bakes the client scale into the
rectangles.
"""

from __future__ import annotations

from pathlib import Path

from beehook.geometry import SourceSpace, native_geometry
from beehook.gsm_compat import overlay_coords_payload
from beehook.model import GlyphMeasurement
from beehook.render_debug import render_overlay_svg


def _geometry(space: SourceSpace):
    return native_geometry(
        sentence="【Ａキタ。】",
        glyphs=(
            GlyphMeasurement(engine_index=2, x=100, y=200, width=20, height=30, text="Ａ"),
            GlyphMeasurement(engine_index=3, x=120, y=200, width=40, height=30, text="キタ"),
            GlyphMeasurement(engine_index=4, x=160, y=200, width=20, height=30, text="。"),
        ),
        space=space,
        integration_id="mages-steins-gate-steam",
    )


def test_native_and_non_native_clients_share_one_logical_source() -> None:
    native_space = SourceSpace.from_client(
        client_width=1280, client_height=720, scale_x=1.0, scale_y=1.0
    )
    scaled_space = SourceSpace.from_client(
        client_width=1920, client_height=1080, scale_x=1.5, scale_y=1.5
    )
    assert (native_space.width, native_space.height) == (1280, 720)
    assert (scaled_space.width, scaled_space.height) == (1280, 720)

    native_payload = overlay_coords_payload(_geometry(native_space))
    scaled_payload = overlay_coords_payload(_geometry(scaled_space))
    # Transforms stay in logical source space: the rectangles are identical
    # regardless of the client pixel size the frame was captured at.
    assert native_payload == scaled_payload


def test_debug_overlay_artifacts_render_for_two_client_sizes(tmp_path: Path) -> None:
    sizes = {
        "native-1280x720": SourceSpace.from_client(
            client_width=1280, client_height=720, scale_x=1.0, scale_y=1.0
        ),
        "scaled-1920x1080-1.5x": SourceSpace.from_client(
            client_width=1920, client_height=1080, scale_x=1.5, scale_y=1.5
        ),
    }
    written = []
    for name, space in sizes.items():
        svg = render_overlay_svg(_geometry(space))
        # Artifact is a self-contained SVG sized to the LOGICAL source space.
        assert svg.startswith("<svg")
        assert 'width="1280"' in svg and 'height="720"' in svg
        # Every logical line/word rectangle appears as a drawn <rect>.
        assert svg.count("<rect") >= 4  # 1 line + 3 words
        assert "Ａキタ。" in svg
        out = tmp_path / f"overlay-{name}.svg"
        out.write_text(svg, encoding="utf-8")
        written.append(out)
    assert all(p.exists() and p.stat().st_size > 0 for p in written)
