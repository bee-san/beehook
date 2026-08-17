"""Native engine-logical geometry construction (Card 3).

``geometry.py`` is a pure, platform-neutral subsystem: it turns *already
sanitized* glyph measurements plus a live-derived logical source size into an
immutable ``NativeTextGeometry`` DTO. It knows nothing about the GSM/OwOCR wire
casing (that lives in ``gsm_compat.py``) — it owns union bounds, vertical-centre
line grouping, half-open glyph ranges, and producer trust metadata only.
"""

from __future__ import annotations

import math
import random

import pytest

from beehook.geometry import (
    GeometryError,
    NativeTextGeometry,
    SourceSpace,
    native_geometry,
)
from beehook.model import GlyphMeasurement


def _glyphs() -> tuple[GlyphMeasurement, ...]:
    # The three glyphs from the frozen golden fixture (Ａ / キタ / 。).
    return (
        GlyphMeasurement(engine_index=2, x=100, y=200, width=20, height=30, text="Ａ"),
        GlyphMeasurement(engine_index=3, x=120, y=200, width=40, height=30, text="キタ"),
        GlyphMeasurement(engine_index=4, x=160, y=200, width=20, height=30, text="。"),
    )


def _space() -> SourceSpace:
    return SourceSpace(width=1280, height=720)


# --- source space -----------------------------------------------------------


def test_source_space_rejects_non_positive_dimensions() -> None:
    with pytest.raises(GeometryError):
        SourceSpace(width=0, height=720)
    with pytest.raises(GeometryError):
        SourceSpace(width=1280, height=-1)


def test_source_space_rejects_over_limit_dimensions() -> None:
    with pytest.raises(GeometryError):
        SourceSpace(width=16385, height=720)


def test_source_space_from_client_derives_logical_dims_live() -> None:
    # Non-native scaling: a 1920x1080 client rendered at 1.5x is a 1280x720
    # logical source. The logical dims are derived live from the scale, never
    # assumed to equal the client size.
    space = SourceSpace.from_client(
        client_width=1920, client_height=1080, scale_x=1.5, scale_y=1.5
    )
    assert (space.width, space.height) == (1280, 720)


def test_source_space_rounding_matches_javascript_for_positive_half() -> None:
    space = SourceSpace.from_client(
        client_width=5, client_height=5, scale_x=2, scale_y=2
    )
    assert (space.width, space.height) == (3, 3)


@pytest.mark.parametrize(
    "scale",
    [0, -1, 16.000001, math.inf, -math.inf, math.nan, True, 10**1000],
)
def test_source_space_scale_must_be_finite_positive_and_at_most_16(
    scale: float,
) -> None:
    with pytest.raises(GeometryError):
        SourceSpace.from_client(
            client_width=1280,
            client_height=720,
            scale_x=scale,
            scale_y=1.0,
        )


def test_source_space_from_client_accepts_exact_dimension_and_scale_limits() -> None:
    space = SourceSpace.from_client(
        client_width=16384,
        client_height=16384,
        scale_x=16.0,
        scale_y=16.0,
    )
    assert space == SourceSpace(width=1024, height=1024)


def test_source_space_bounds_derived_dimensions_not_scaled_client_pixels() -> None:
    space = SourceSpace.from_client(
        client_width=32768,
        client_height=32768,
        scale_x=2.0,
        scale_y=2.0,
    )
    assert space == SourceSpace(width=16384, height=16384)

    with pytest.raises(GeometryError, match="derived source dimensions"):
        SourceSpace.from_client(
            client_width=32769,
            client_height=32768,
            scale_x=2.0,
            scale_y=2.0,
        )


@pytest.mark.parametrize(
    ("width", "height"),
    [(0, 720), (1280, 0), (16385, 720), (1280, 16385), (True, 720)],
)
def test_source_space_from_client_rejects_nonpositive_or_oversized_logical_dimensions(
    width: int,
    height: int,
) -> None:
    with pytest.raises(GeometryError):
        SourceSpace.from_client(
            client_width=width,
            client_height=height,
            scale_x=1.0,
            scale_y=1.0,
        )


# --- single horizontal line -------------------------------------------------


def test_single_line_unions_glyph_bounds() -> None:
    geometry = native_geometry(
        sentence="【Ａキタ。】",
        glyphs=_glyphs(),
        space=_space(),
        integration_id="mages-steins-gate-steam",
    )
    assert isinstance(geometry, NativeTextGeometry)
    # Union of x=100..180, y=200..230.
    assert geometry.bounds == (100, 200, 80, 30)


def test_single_line_has_one_line_with_half_open_glyph_range() -> None:
    geometry = native_geometry(
        sentence="【Ａキタ。】",
        glyphs=_glyphs(),
        space=_space(),
        integration_id="mages-steins-gate-steam",
    )
    assert len(geometry.lines) == 1
    line = geometry.lines[0]
    assert line.bounds == (100, 200, 80, 30)
    # Half-open range indexes geometry.glyphs, not the sentence or engine index.
    assert (line.glyph_start, line.glyph_end) == (0, 3)


def test_glyphs_preserved_in_reading_order_with_engine_index_and_text() -> None:
    geometry = native_geometry(
        sentence="【Ａキタ。】",
        glyphs=_glyphs(),
        space=_space(),
        integration_id="mages-steins-gate-steam",
    )
    assert [(g.engine_index, g.text) for g in geometry.glyphs] == [
        (2, "Ａ"),
        (3, "キタ"),
        (4, "。"),
    ]


def test_producer_trust_metadata_is_engine_hook_v1() -> None:
    geometry = native_geometry(
        sentence="s",
        glyphs=_glyphs(),
        space=_space(),
        integration_id="mages-steins-gate-steam",
    )
    assert geometry.producer_kind == "engine-hook"
    assert geometry.producer_version == 1
    assert geometry.integration_id == "mages-steins-gate-steam"


def test_sentence_is_authoritative_and_separate_from_glyph_text() -> None:
    # The sentence carries speaker brackets the glyph run omits; geometry keeps
    # the authoritative sentence verbatim without forcing glyph text to match.
    geometry = native_geometry(
        sentence="【Ａキタ。】",
        glyphs=_glyphs(),
        space=_space(),
        integration_id="mages-steins-gate-steam",
    )
    assert geometry.sentence == "【Ａキタ。】"
    glyph_text = "".join(g.text for g in geometry.glyphs)
    assert glyph_text == "Ａキタ。"  # shorter than the sentence, and that's fine


# --- multi-line grouping by vertical centre ---------------------------------


def test_two_visual_rows_group_into_two_lines() -> None:
    # Row 1 at y=200 (centre 215), row 2 at y=250 (centre 265). The 50px centre
    # gap exceeds half the 30px glyph height, so they are distinct lines.
    glyphs = (
        GlyphMeasurement(engine_index=0, x=100, y=200, width=20, height=30, text="あ"),
        GlyphMeasurement(engine_index=1, x=120, y=200, width=20, height=30, text="い"),
        GlyphMeasurement(engine_index=2, x=100, y=250, width=20, height=30, text="う"),
    )
    geometry = native_geometry(
        sentence="あいう",
        glyphs=glyphs,
        space=_space(),
        integration_id="p",
    )
    assert len(geometry.lines) == 2
    first, second = geometry.lines
    assert (first.glyph_start, first.glyph_end) == (0, 2)
    assert (second.glyph_start, second.glyph_end) == (2, 3)
    # Each line's bounds union only its own glyphs.
    assert first.bounds == (100, 200, 40, 30)
    assert second.bounds == (100, 250, 20, 30)
    # The overall bounds span both rows.
    assert geometry.bounds == (100, 200, 40, 80)


def test_glyphs_on_the_same_row_with_small_jitter_stay_one_line() -> None:
    # A few px of vertical jitter within the same visual row does not split it.
    glyphs = (
        GlyphMeasurement(engine_index=0, x=100, y=200, width=20, height=30, text="A"),
        GlyphMeasurement(engine_index=1, x=120, y=203, width=20, height=28, text="B"),
    )
    geometry = native_geometry(
        sentence="AB", glyphs=glyphs, space=_space(), integration_id="p"
    )
    assert len(geometry.lines) == 1
    assert geometry.lines[0].glyph_end == 2


@pytest.mark.parametrize(
    ("delta", "expected_lines"),
    [(12, 1), (-12, 1), (13, 2), (-13, 2)],
)
def test_line_grouping_uses_the_exact_pinned_12px_centre_tolerance(
    delta: int,
    expected_lines: int,
) -> None:
    glyphs = (
        GlyphMeasurement(engine_index=0, x=0, y=0, width=1, height=2, text="A"),
        GlyphMeasurement(
            engine_index=1, x=1, y=delta, width=1, height=2, text="B"
        ),
    )

    geometry = native_geometry(
        sentence="AB", glyphs=glyphs, space=_space(), integration_id="p"
    )

    assert len(geometry.lines) == expected_lines


def test_line_grouping_boundary_sweep_is_deterministic() -> None:
    for delta in range(-20, 21):
        glyphs = (
            GlyphMeasurement(
                engine_index=0, x=0, y=100, width=1, height=2, text="A"
            ),
            GlyphMeasurement(
                engine_index=1,
                x=1,
                y=100 + delta,
                width=1,
                height=2,
                text="B",
            ),
        )
        geometry = native_geometry(
            sentence="AB", glyphs=glyphs, space=_space(), integration_id="p"
        )
        assert len(geometry.lines) == (1 if abs(delta) <= 12 else 2)


# --- negative and intermediate coordinates ----------------------------------


def test_negative_logical_coordinates_are_accepted_and_unioned() -> None:
    # A glyph can sit at negative logical coordinates mid-layout (D13). The
    # union must span the negative origin, not clamp it to zero.
    glyphs = (
        GlyphMeasurement(engine_index=0, x=-40, y=-10, width=20, height=30, text="X"),
        GlyphMeasurement(engine_index=1, x=-20, y=-10, width=20, height=30, text="Y"),
    )
    geometry = native_geometry(
        sentence="XY", glyphs=glyphs, space=_space(), integration_id="p"
    )
    assert geometry.bounds == (-40, -10, 40, 30)


def test_intermediate_coordinate_at_boundary_is_accepted() -> None:
    # Origins and every derived right/bottom corner remain inside +/-32768.
    ok = native_geometry(
        sentence="Z",
        glyphs=(
            GlyphMeasurement(
                engine_index=0,
                x=32767,
                y=-32768,
                width=1,
                height=1,
                text="Z",
            ),
        ),
        space=_space(),
        integration_id="p",
    )
    assert ok.bounds == (32767, -32768, 1, 1)
    with pytest.raises(GeometryError):
        native_geometry(
            sentence="Z",
            glyphs=(
                GlyphMeasurement(
                    engine_index=0,
                    x=32768,
                    y=0,
                    width=1,
                    height=1,
                    text="Z",
                ),
            ),
            space=_space(),
            integration_id="p",
        )


def test_engine_index_is_bounded_to_the_pinned_gsm_capacity() -> None:
    accepted = native_geometry(
        sentence="Z",
        glyphs=(
            GlyphMeasurement(
                engine_index=1999, x=0, y=0, width=1, height=1, text="Z"
            ),
        ),
        space=_space(),
        integration_id="p",
    )
    assert accepted.glyphs[0].engine_index == 1999

    with pytest.raises(GeometryError):
        native_geometry(
            sentence="Z",
            glyphs=(
                GlyphMeasurement(
                    engine_index=2000, x=0, y=0, width=1, height=1, text="Z"
                ),
            ),
            space=_space(),
            integration_id="p",
        )


@pytest.mark.parametrize(
    "glyphs",
    [
        (
            GlyphMeasurement(
                engine_index=0, x=-32768, y=0, width=1, height=1, text="A"
            ),
            GlyphMeasurement(
                engine_index=1, x=32768, y=0, width=1, height=1, text="B"
            ),
        ),
        (
            GlyphMeasurement(
                engine_index=0, x=0, y=-32768, width=1, height=1, text="A"
            ),
            GlyphMeasurement(
                engine_index=1, x=0, y=32768, width=1, height=1, text="B"
            ),
        ),
    ],
    ids=["line-width-overflow", "geometry-height-overflow"],
)
def test_derived_union_bounds_cannot_exceed_gsm_limits(
    glyphs: tuple[GlyphMeasurement, ...],
) -> None:
    with pytest.raises(GeometryError):
        native_geometry(
            sentence="AB", glyphs=glyphs, space=_space(), integration_id="p"
        )


def test_seeded_union_and_reading_order_sweep() -> None:
    rng = random.Random(0xC0FFEE)
    for _ in range(64):
        count = rng.randint(1, 40)
        engine_indices = list(range(count))
        rng.shuffle(engine_indices)
        measurements = tuple(
            GlyphMeasurement(
                engine_index=engine_index,
                x=rng.randint(-500, 500),
                y=100 + rng.randint(-12, 12),
                width=rng.randint(1, 30),
                height=10,
                text=chr(65 + position % 26),
            )
            for position, engine_index in enumerate(engine_indices)
        )

        geometry = native_geometry(
            sentence="x",
            glyphs=measurements,
            space=_space(),
            integration_id="seeded",
        )

        assert [glyph.engine_index for glyph in geometry.glyphs] == engine_indices
        min_x = min(glyph.x for glyph in measurements)
        min_y = min(glyph.y for glyph in measurements)
        max_x = max(glyph.x + glyph.width for glyph in measurements)
        max_y = max(glyph.y + glyph.height for glyph in measurements)
        assert geometry.bounds == (min_x, min_y, max_x - min_x, max_y - min_y)
        assert geometry == native_geometry(
            sentence="x",
            glyphs=measurements,
            space=_space(),
            integration_id="seeded",
        )


# --- unicode scalar / glyph-slot mismatch -----------------------------------


def test_multi_scalar_glyph_text_is_one_glyph_slot() -> None:
    # A single engine glyph can render multiple Unicode scalars ("キタ"). It is
    # ONE glyph slot; glyphStart/glyphEnd index slots, never string scalars.
    glyphs = (
        GlyphMeasurement(engine_index=3, x=0, y=0, width=40, height=30, text="キタ"),
    )
    geometry = native_geometry(
        sentence="キタ", glyphs=glyphs, space=_space(), integration_id="p"
    )
    assert len(geometry.glyphs) == 1
    assert geometry.lines[0].glyph_end == 1  # slot count, not len("キタ") == 2


def test_astral_plane_glyph_text_is_preserved() -> None:
    # A supplementary-plane scalar is two JavaScript UTF-16 code units.
    glyphs = (
        GlyphMeasurement(engine_index=0, x=0, y=0, width=24, height=24, text="\U00020bb7"),
    )
    geometry = native_geometry(
        sentence="\U00020bb7", glyphs=glyphs, space=_space(), integration_id="p"
    )
    assert geometry.glyphs[0].text == "\U00020bb7"


def test_glyph_text_limit_is_measured_in_javascript_utf16_code_units() -> None:
    accepted = native_geometry(
        sentence="x",
        glyphs=(
            GlyphMeasurement(
                engine_index=0,
                x=0,
                y=0,
                width=1,
                height=1,
                text="\U0001f600" * 16,
            ),
        ),
        space=_space(),
        integration_id="p",
    )
    assert accepted.glyphs[0].text == "\U0001f600" * 16

    with pytest.raises(GeometryError, match="32|UTF-16|length"):
        native_geometry(
            sentence="x",
            glyphs=(
                GlyphMeasurement(
                    engine_index=0,
                    x=0,
                    y=0,
                    width=1,
                    height=1,
                    text="\U0001f600" * 17,
                ),
            ),
            space=_space(),
            integration_id="p",
        )


def test_integration_id_limit_is_measured_in_javascript_utf16_code_units() -> None:
    glyph = (
        GlyphMeasurement(
            engine_index=0, x=0, y=0, width=1, height=1, text="x"
        ),
    )
    accepted = native_geometry(
        sentence="x",
        glyphs=glyph,
        space=_space(),
        integration_id="\U0001f600" * 64,
    )
    assert accepted.integration_id == "\U0001f600" * 64

    with pytest.raises(GeometryError, match="128|UTF-16|length"):
        native_geometry(
            sentence="x",
            glyphs=glyph,
            space=_space(),
            integration_id="\U0001f600" * 65,
        )


@pytest.mark.parametrize(
    ("text", "units"),
    [
        ("A" * 32, 32),
        ("\U0001f600" * 16, 32),
        ("A" * 30 + "\U0001f600", 32),
        ("A" * 31 + "\U0001f600", 33),
    ],
)
def test_utf16_length_boundary_sweep(text: str, units: int) -> None:
    glyph = GlyphMeasurement(
        engine_index=0, x=0, y=0, width=1, height=1, text=text
    )
    if units <= 32:
        geometry = native_geometry(
            sentence="x",
            glyphs=(glyph,),
            space=_space(),
            integration_id="p",
        )
        assert geometry.glyphs[0].text == text
    else:
        with pytest.raises(GeometryError):
            native_geometry(
                sentence="x",
                glyphs=(glyph,),
                space=_space(),
                integration_id="p",
            )


# --- malformed data rejection -----------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        GlyphMeasurement(engine_index=0, x=0, y=0, width=0, height=30, text="A"),   # zero width
        GlyphMeasurement(engine_index=0, x=0, y=0, width=20, height=0, text="A"),   # zero height
        GlyphMeasurement(engine_index=0, x=0, y=0, width=4097, height=30, text="A"),  # over dim
        GlyphMeasurement(engine_index=-1, x=0, y=0, width=20, height=30, text="A"),  # negative idx
        GlyphMeasurement(engine_index=0, x=0, y=0, width=20, height=30, text=""),    # empty text
        GlyphMeasurement(engine_index=0, x=0, y=0, width=20, height=30, text="a" * 33),  # long text
    ],
)
def test_malformed_glyph_is_rejected(bad: GlyphMeasurement) -> None:
    with pytest.raises(GeometryError):
        native_geometry(sentence="A", glyphs=(bad,), space=_space(), integration_id="p")


def test_empty_glyph_run_is_rejected() -> None:
    with pytest.raises(GeometryError):
        native_geometry(sentence="A", glyphs=(), space=_space(), integration_id="p")


def test_over_limit_glyph_count_is_rejected() -> None:
    many = tuple(
        GlyphMeasurement(engine_index=i, x=i, y=0, width=1, height=1, text="a")
        for i in range(2001)
    )
    with pytest.raises(GeometryError):
        native_geometry(sentence="a", glyphs=many, space=_space(), integration_id="p")


def test_empty_sentence_and_bad_integration_id_are_rejected() -> None:
    g = (GlyphMeasurement(engine_index=0, x=0, y=0, width=20, height=30, text="A"),)
    with pytest.raises(GeometryError):
        native_geometry(sentence="", glyphs=g, space=_space(), integration_id="p")
    with pytest.raises(GeometryError):
        native_geometry(sentence="A", glyphs=g, space=_space(), integration_id="")
    with pytest.raises(GeometryError):
        native_geometry(sentence="A", glyphs=g, space=_space(), integration_id="x" * 129)
