"""Native engine-logical text geometry (Card 3).

This module is a pure, platform-neutral subsystem. It converts *already
sanitized* :class:`~beehook.model.GlyphMeasurement` values plus a live-derived
logical :class:`SourceSpace` into an immutable :class:`NativeTextGeometry`.

Responsibilities kept here (and nowhere else):

* union bounds of a glyph run and of each display line,
* vertical-centre line grouping (glyphs on the same visual row share a line),
* half-open ``glyph_start``/``glyph_end`` ranges that index ``glyphs`` — never
  the authoritative ``sentence`` and never engine indices,
* producer trust metadata (``engine-hook`` / version 1 / ``integrationId``).

It deliberately does NOT know the GSM/OwOCR field casing; that is
``gsm_compat.py``'s sole job. Estimated/proportional glyph boxes are out of
scope: this subsystem only ever describes exact measured glyph rectangles.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ._text import utf16_code_units
from .model import GlyphMeasurement

# Sanitization limits mirrored from the current consumer contract
# (docs/coordinate-contract.md "Sanitization limits").
MAX_GLYPHS = 2000
MAX_LINES = 2000
MAX_SPACE_DIMENSION = 16384
MAX_GLYPH_DIMENSION = 4096
MAX_COORDINATE_MAGNITUDE = 32768
MAX_GLYPH_TEXT_LEN = 32
MAX_INTEGRATION_ID_LEN = 128
MAX_RENDER_SCALE = 16.0
LINE_GROUP_TOLERANCE = 12

# A rectangle as (x, y, width, height) in logical source space. x/y are signed
# integers (glyphs sit at negative logical coordinates mid-layout); width and
# height are strictly positive.
Rect = tuple[int, int, int, int]


class GeometryError(ValueError):
    """A measurement or dimension violated an explicit geometry bound."""


@dataclass(frozen=True, slots=True)
class SourceSpace:
    """The engine-logical coordinate space glyph rectangles live in.

    ``width``/``height`` are the *logical* source dimensions. When the engine
    renders into a scaled window client, use :meth:`from_client` so the logical
    size is derived live from the scale rather than assumed equal to the client
    pixel size.
    """

    width: int
    height: int

    def __post_init__(self) -> None:
        for name, value in (("width", self.width), ("height", self.height)):
            if isinstance(value, bool) or not isinstance(value, int):
                raise GeometryError(f"{name} must be an int, got {type(value).__name__}")
            if not (1 <= value <= MAX_SPACE_DIMENSION):
                raise GeometryError(
                    f"{name} must be in 1..{MAX_SPACE_DIMENSION}, got {value}"
                )

    @classmethod
    def from_client(
        cls,
        *,
        client_width: int,
        client_height: int,
        scale_x: float,
        scale_y: float,
    ) -> "SourceSpace":
        """Derive the logical source size live from a client rect and scale.

        ``logical = round(client / scale)``. A scaled 1920x1080 client at 1.5x
        is a 1280x720 logical source, so glyph coordinates (which are logical)
        stay in the same space regardless of the client's pixel size.
        """
        if any(
            isinstance(value, bool) or not isinstance(value, int)
            for value in (client_width, client_height)
        ):
            raise GeometryError("client dimensions must be integers")
        if client_width <= 0 or client_height <= 0:
            raise GeometryError("client dimensions must be positive")
        for value in (scale_x, scale_y):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value <= 0
                or value > MAX_RENDER_SCALE
                or not math.isfinite(value)
            ):
                raise GeometryError(
                    f"scale must be finite and in (0, {MAX_RENDER_SCALE:g}]"
                )
        try:
            width = math.floor(client_width / scale_x + 0.5)
            height = math.floor(client_height / scale_y + 0.5)
        except (OverflowError, ValueError) as exc:
            raise GeometryError("derived source dimensions are outside bounds") from exc
        if not (
            1 <= width <= MAX_SPACE_DIMENSION
            and 1 <= height <= MAX_SPACE_DIMENSION
        ):
            raise GeometryError(
                f"derived source dimensions must be in 1..{MAX_SPACE_DIMENSION}"
            )
        return cls(width=width, height=height)


@dataclass(frozen=True, slots=True)
class Glyph:
    """One exact glyph rectangle in logical source space."""

    engine_index: int
    text: str
    x: int
    y: int
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class Line:
    """A display line: its union bounds and a half-open range into ``glyphs``."""

    bounds: Rect
    glyph_start: int
    glyph_end: int


@dataclass(frozen=True, slots=True)
class NativeTextGeometry:
    """Immutable engine-logical geometry with authoritative sentence kept apart."""

    sentence: str
    space: SourceSpace
    bounds: Rect
    lines: tuple[Line, ...]
    glyphs: tuple[Glyph, ...]
    integration_id: str
    producer_kind: str = "engine-hook"
    producer_version: int = 1


def _validate_glyph(measurement: GlyphMeasurement) -> Glyph:
    if type(measurement) is not GlyphMeasurement:
        raise GeometryError("glyph entries must be GlyphMeasurement values")
    idx = measurement.engine_index
    if (
        isinstance(idx, bool)
        or not isinstance(idx, int)
        or not 0 <= idx < MAX_GLYPHS
    ):
        raise GeometryError(
            f"engine_index must be an int in 0..{MAX_GLYPHS - 1}, got {idx!r}"
        )
    for name, value in (("x", measurement.x), ("y", measurement.y)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise GeometryError(f"{name} must be an int, got {type(value).__name__}")
        if abs(value) > MAX_COORDINATE_MAGNITUDE:
            raise GeometryError(
                f"{name} magnitude {value} exceeds {MAX_COORDINATE_MAGNITUDE}"
            )
    for name, value in (("width", measurement.width), ("height", measurement.height)):
        if isinstance(value, bool) or not isinstance(value, int):
            raise GeometryError(f"{name} must be an int, got {type(value).__name__}")
        if not (1 <= value <= MAX_GLYPH_DIMENSION):
            raise GeometryError(
                f"{name} must be in 1..{MAX_GLYPH_DIMENSION}, got {value}"
            )
    right = measurement.x + measurement.width
    bottom = measurement.y + measurement.height
    if not (
        -MAX_COORDINATE_MAGNITUDE <= right <= MAX_COORDINATE_MAGNITUDE
        and -MAX_COORDINATE_MAGNITUDE <= bottom <= MAX_COORDINATE_MAGNITUDE
    ):
        raise GeometryError("derived glyph coordinates exceed GSM geometry limits")
    text = measurement.text
    if not isinstance(text, str) or not text:
        raise GeometryError("glyph text must be a non-empty str")
    try:
        text_units = utf16_code_units(text, stop_after=MAX_GLYPH_TEXT_LEN)
    except ValueError as exc:
        raise GeometryError("glyph text contains invalid Unicode") from exc
    if text_units > MAX_GLYPH_TEXT_LEN:
        raise GeometryError("glyph text must be at most 32 UTF-16 code units")
    return Glyph(
        engine_index=idx,
        text=text,
        x=measurement.x,
        y=measurement.y,
        width=measurement.width,
        height=measurement.height,
    )


def _union(rects: list[Rect]) -> Rect:
    min_x = min(r[0] for r in rects)
    min_y = min(r[1] for r in rects)
    max_x = max(r[0] + r[2] for r in rects)
    max_y = max(r[1] + r[3] for r in rects)
    result = (min_x, min_y, max_x - min_x, max_y - min_y)
    x, y, width, height = result
    if (
        abs(x) > MAX_COORDINATE_MAGNITUDE
        or abs(y) > MAX_COORDINATE_MAGNITUDE
        or abs(max_x) > MAX_COORDINATE_MAGNITUDE
        or abs(max_y) > MAX_COORDINATE_MAGNITUDE
        or not 1 <= width <= MAX_SPACE_DIMENSION
        or not 1 <= height <= MAX_SPACE_DIMENSION
    ):
        raise GeometryError("derived union bounds exceed GSM geometry limits")
    return result


def native_geometry(
    *,
    sentence: str,
    glyphs: tuple[GlyphMeasurement, ...],
    space: SourceSpace,
    integration_id: str,
) -> NativeTextGeometry:
    """Build :class:`NativeTextGeometry` from sanitized glyph measurements.

    ``glyphs`` are kept in reading order (the order they were measured in). A
    single display line is produced for now; line grouping by vertical centre is
    layered on in a later tracer bullet.
    """
    if not isinstance(sentence, str) or not sentence:
        raise GeometryError("sentence must be a non-empty str")
    if not isinstance(integration_id, str) or not integration_id:
        raise GeometryError("integration_id must be a non-empty str")
    try:
        integration_units = utf16_code_units(
            integration_id,
            stop_after=MAX_INTEGRATION_ID_LEN,
        )
    except ValueError as exc:
        raise GeometryError("integration_id contains invalid Unicode") from exc
    if integration_units > MAX_INTEGRATION_ID_LEN:
        raise GeometryError(
            "integration_id must be at most 128 UTF-16 code units"
        )
    if len(glyphs) > MAX_GLYPHS:
        raise GeometryError(f"glyph count {len(glyphs)} exceeds {MAX_GLYPHS}")
    if not glyphs:
        raise GeometryError("native_geometry requires at least one glyph")

    validated = tuple(_validate_glyph(g) for g in glyphs)
    lines = _group_lines(validated)
    bounds = _union([line.bounds for line in lines])
    return NativeTextGeometry(
        sentence=sentence,
        space=space,
        bounds=bounds,
        lines=lines,
        glyphs=validated,
        integration_id=integration_id,
    )


def _group_lines(glyphs: tuple[Glyph, ...]) -> tuple[Line, ...]:
    """Group glyphs (in reading order) into display lines by vertical centre.

    A glyph joins the current line when its vertical centre is within the
    pinned MAGES tolerance of 12 logical pixels from the line's first glyph.
    Reading order is preserved: ranges are contiguous.
    """
    lines: list[Line] = []
    start = 0
    line_centre = _centre_y(glyphs[0])
    for i in range(1, len(glyphs)):
        centre = _centre_y(glyphs[i])
        if abs(centre - line_centre) > LINE_GROUP_TOLERANCE:
            lines.append(_line_from(glyphs, start, i))
            start = i
            line_centre = centre
    lines.append(_line_from(glyphs, start, len(glyphs)))
    return tuple(lines)


def _centre_y(glyph: Glyph) -> float:
    return glyph.y + glyph.height / 2


def _line_from(glyphs: tuple[Glyph, ...], start: int, end: int) -> Line:
    rects = [(g.x, g.y, g.width, g.height) for g in glyphs[start:end]]
    return Line(bounds=_union(rects), glyph_start=start, glyph_end=end)
