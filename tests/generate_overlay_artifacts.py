"""Generate debug-overlay SVG artifacts for two client sizes.

Run: ``python -m tests.generate_overlay_artifacts [out_dir]``

Produces one SVG per client size proving the overlay rectangles are identical in
logical source space for a native (1280x720 @ 1.0x) and a non-native
(1920x1080 @ 1.5x) client. Both project into the same 1280x720 logical source.
This is a diagnostic artifact generator, not production UI.
"""

from __future__ import annotations

import sys
from pathlib import Path

from beehook.geometry import SourceSpace, native_geometry
from beehook.model import GlyphMeasurement
from beehook.render_debug import render_overlay_svg

_SIZES = {
    "native-1280x720": dict(client_width=1280, client_height=720, scale_x=1.0, scale_y=1.0),
    "scaled-1920x1080-1.5x": dict(client_width=1920, client_height=1080, scale_x=1.5, scale_y=1.5),
}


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


def main(out_dir: str | Path) -> list[Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, client in _SIZES.items():
        space = SourceSpace.from_client(**client)
        svg = render_overlay_svg(_geometry(space))
        path = out / f"overlay-{name}.svg"
        path.write_text(svg, encoding="utf-8")
        written.append(path)
    return written


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "docs/fixtures/overlay-debug"
    for p in main(target):
        print(p)
