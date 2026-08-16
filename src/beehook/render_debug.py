"""Debug-overlay artifact renderer (diagnostic, not production UI).

Renders a :class:`~beehook.geometry.NativeTextGeometry` to a dependency-free SVG
sized to the LOGICAL source space. Line rectangles are drawn in one colour, word
rectangles in another, with the glyph text as a label. The renderer works purely
in logical source coordinates — it never bakes a client scale into the geometry,
so the same geometry produces the same drawing regardless of the client pixel
size the frame was captured at. This is the visual proof that transforms remain
in logical source space across native and non-native client sizes.
"""

from __future__ import annotations

from xml.sax.saxutils import escape

from .geometry import NativeTextGeometry
from .gsm_compat import overlay_coords_payload


def _rect_bbox(rect: dict) -> tuple[int, int, int, int]:
    """(x, y, width, height) from a clockwise four-corner rectangle."""
    x = rect["x1"]
    y = rect["y1"]
    return x, y, rect["x2"] - x, rect["y4"] - y


def render_overlay_svg(geometry: NativeTextGeometry) -> str:
    """Return an SVG string drawing the overlay rectangles in logical source space."""
    payload = overlay_coords_payload(geometry)
    space = payload["coordinate_space"]
    width = space["source_width"]
    height = space["source_height"]

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        f'<rect x="0" y="0" width="{width}" height="{height}" '
        f'fill="#101014" />',
        f"<!-- integrationId={escape(payload['producer']['integrationId'])} "
        f"mode={space['mode']} bypass_ocr={str(payload['bypass_ocr']).lower()} -->",
    ]

    for line in payload["lines"]:
        lx, ly, lw, lh = _rect_bbox(line["bounding_rect"])
        parts.append(
            f'<rect x="{lx}" y="{ly}" width="{lw}" height="{lh}" '
            f'fill="none" stroke="#4fc3f7" stroke-width="2" />'
        )
        parts.append(
            f'<text x="{lx}" y="{ly - 4}" fill="#4fc3f7" '
            f'font-size="16">{escape(line["text"])}</text>'
        )
        for word in line["words"]:
            wx, wy, ww, wh = _rect_bbox(word["bounding_rect"])
            parts.append(
                f'<rect x="{wx}" y="{wy}" width="{ww}" height="{wh}" '
                f'fill="none" stroke="#ffb74d" stroke-width="1" '
                f'stroke-dasharray="3 2" />'
            )

    parts.append("</svg>")
    return "\n".join(parts)
