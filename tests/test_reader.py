"""Bounded, torn-read-safe polling reader over the MAGES glyph arrays.

The reader (``beehook.reader``) is the external ReadProcessMemory acquisition
path (no injection): it snapshots five parallel engine arrays — count, uint16
codes, int32 metrics, signed int32 positions, and two float32 render scales —
in one consistency-checked transaction, decodes the codes into the
authoritative sentence via the profile ``decoder.py``, merges the raw exact
glyph measurements onto each glyph by ENGINE index, reads the live coordinate
space (client rect + scales), and emits one normalized internal ``ReaderEvent``.

Every property that a live Windows session would exercise — torn reads, a
retry limit, a short/unreadable region, a target that exits mid-poll, an
oversized count clamp, signed positions, an invalid scale, and geometry
failure never suppressing decoded text — is a deterministic Linux test here,
driven by the ``tests.fakes.memory`` doubles that satisfy the reader's narrow
module-relative protocols.

The array layout (RVAs / strides / metric field offsets / capacity) is the one
frozen in ``docs/mages-ocrless-hook-analysis.md`` Stage 5.
"""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from beehook.clock import FakeClock
from beehook.decode import load_charset_tables, load_profile_decoder
from beehook.platform.base import PlatformError
from beehook.reader import (
    ArrayLayout,
    CoordinateSpace,
    PollingReader,
    ReaderEvent,
)
from tests.conftest import PROFILE_ROOT
from tests.fakes.memory import FakeArrayMemory, FakeWindowMetrics

PROFILE_DIR = PROFILE_ROOT / "mages-steins-gate-steam"

# The frozen MAGES layout (analysis doc Stage 5). Module-relative RVAs.
COUNT_RVA = 0x12F51B4
CODES_RVA = 0x12F51B8
METRICS_RVA = 0x12F8098
POSITIONS_RVA = 0x12FFD98
SCALE_X_RVA = 0x121DC28
SCALE_Y_RVA = 0x121DC2C

# Placeholder charset ASCII slots (see profiles/.../charset.txt).
_H, _I = 0x0048, 0x0049
LINE_END = 0x8003


def _layout() -> ArrayLayout:
    return ArrayLayout(
        module="Game.exe",
        count_rva=COUNT_RVA,
        codes_rva=CODES_RVA,
        metrics_rva=METRICS_RVA,
        positions_rva=POSITIONS_RVA,
        scale_x_rva=SCALE_X_RVA,
        scale_y_rva=SCALE_Y_RVA,
    )


def _memory_with(count: int, codes: list[int],
                 metrics: list[tuple[int, int, int, int]],
                 positions: list[tuple[int, int]],
                 scale_x: float = 1.0, scale_y: float = 1.0) -> FakeArrayMemory:
    mem = FakeArrayMemory()
    mem.set_u32(COUNT_RVA, count)
    mem.set_u16_array(CODES_RVA, codes)
    mem.set_metrics(METRICS_RVA, metrics)
    mem.set_positions(POSITIONS_RVA, positions)
    mem.set_f32(SCALE_X_RVA, scale_x)
    mem.set_f32(SCALE_Y_RVA, scale_y)
    return mem


def _reader(mem: FakeArrayMemory, window: FakeWindowMetrics | None = None,
            **kwargs) -> PollingReader:
    tables = load_charset_tables(PROFILE_DIR, overrides=None)
    decoder = load_profile_decoder(PROFILE_DIR, "decoder.py")
    return PollingReader(
        memory=mem,
        window=window if window is not None else FakeWindowMetrics(),
        decoder=decoder,
        tables=tables,
        layout=_layout(),
        clock=FakeClock(),
        hook_id="dialogue",
        encoding="decoder:decoder.py",
        **kwargs,
    )


def test_happy_path_snapshot_decodes_sentence_and_merges_measurements() -> None:
    # 'H','I' glyphs + trailing line-end control (3 engine slots).
    mem = _memory_with(
        count=3,
        codes=[_H, _I, LINE_END],
        metrics=[(20, 32, 24, 30), (20, 32, 26, 30), (0, 0, 0, 0)],
        positions=[(100, 200), (124, 200), (0, 0)],
        scale_x=1.0,
        scale_y=1.0,
    )
    event = _reader(mem).snapshot()

    assert isinstance(event, ReaderEvent)
    # The authoritative sentence comes from the profile decoder.
    assert event.sentence == "HI"
    # Two measured glyphs (the control gets no box), keyed on ENGINE index.
    by_index = {g.engine_index: g for g in event.glyphs}
    assert set(by_index) == {0, 1}
    assert by_index[0].text == "H"
    # Metrics: width is field +8 (advance), height is field +0x0C (analysis doc).
    assert (by_index[0].x, by_index[0].y) == (100, 200)
    assert (by_index[0].width, by_index[0].height) == (24, 30)
    assert (by_index[1].x, by_index[1].y) == (124, 200)
    assert (by_index[1].width, by_index[1].height) == (26, 30)


def test_snapshot_carries_the_live_coordinate_space() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
        scale_x=1.5,
        scale_y=1.25,
    )
    window = FakeWindowMetrics(width=1920, height=1080)
    event = _reader(mem, window).snapshot()

    space = event.coordinate_space
    assert isinstance(space, CoordinateSpace)
    assert space.kind == "scaled-window-client"
    assert space.client_width == 1920
    assert space.client_height == 1080
    assert space.scale_x == 1.5
    assert space.scale_y == 1.25


def test_signed_positions_are_preserved() -> None:
    # Glyphs legitimately sit at negative logical coordinates mid-layout; the
    # positions are read signed (int32), never coerced to unsigned.
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(-40, -12), (0, 0)],
    )
    event = _reader(mem).snapshot()
    box = {g.engine_index: g for g in event.glyphs}[0]
    assert (box.x, box.y) == (-40, -12)


def test_count_is_clamped_to_the_engine_capacity() -> None:
    # A count past the engine's 2000-glyph capacity is clamped, not trusted;
    # the reader must only read/decode the clamped number of code slots.
    codes = [_H] * 2000
    metrics = [(20, 32, 24, 30)] * 2000
    positions = [(0, 0)] * 2000
    mem = _memory_with(
        count=5000,  # implausible / hostile count
        codes=codes,
        metrics=metrics,
        positions=positions,
    )
    event = _reader(mem).snapshot()
    # Never more than MAX_CODES glyphs regardless of the reported count.
    assert len(event.glyphs) <= 2000
    # The codes read never exceeded the clamped capacity.
    max_codes_read = max(
        (size for rva, size in mem.read_calls if rva == CODES_RVA), default=0
    )
    assert max_codes_read <= 2000 * 2  # uint16 stride


def test_zero_count_yields_no_glyphs_and_empty_sentence() -> None:
    mem = _memory_with(count=0, codes=[], metrics=[], positions=[])
    event = _reader(mem).snapshot()
    assert event.sentence == ""
    assert event.glyphs == ()


def test_a_torn_snapshot_retries_and_succeeds_within_the_limit() -> None:
    # The count changes once mid-pass (a new line landing), then stabilizes.
    # The reader must detect the tear via the re-read count and retry, landing
    # on a consistent snapshot rather than emitting a half-updated array.
    mem = _memory_with(
        count=3,
        codes=[_H, _I, LINE_END],
        metrics=[(20, 32, 24, 30), (20, 32, 26, 30), (0, 0, 0, 0)],
        positions=[(100, 200), (124, 200), (0, 0)],
    )
    state = {"tears": 0}

    def tear_once(rva: int, size: int) -> None:
        # On the very first count read, bump the count so the post-read
        # verification sees a different value → torn → retry. Then heal.
        if rva == COUNT_RVA and state["tears"] == 0:
            state["tears"] += 1
            mem.set_u32(COUNT_RVA, 2)

            def heal(r: int, s: int) -> None:
                mem.set_u32(COUNT_RVA, 3)
                mem.on_read = None

            mem.on_read = heal

    mem.on_read = tear_once
    event = _reader(mem, max_retries=4).snapshot()
    assert event.sentence == "HI"
    assert state["tears"] == 1


def test_a_persistently_unstable_snapshot_fails_after_the_retry_limit() -> None:
    # Count changes on every read: the snapshot can never be made consistent,
    # so the reader gives up after a bounded number of retries with a
    # PlatformError rather than looping forever or emitting torn data.
    mem = _memory_with(
        count=3,
        codes=[_H, _I, LINE_END],
        metrics=[(20, 32, 24, 30), (20, 32, 26, 30), (0, 0, 0, 0)],
        positions=[(100, 200), (124, 200), (0, 0)],
    )
    flip = {"n": 3}

    def always_tear(rva: int, size: int) -> None:
        if rva == COUNT_RVA:
            flip["n"] += 1
            mem.set_u32(COUNT_RVA, flip["n"])

    mem.on_read = always_tear
    with pytest.raises(PlatformError, match="(?i)consistent|torn|unstable|retries"):
        _reader(mem, max_retries=3).snapshot()


def test_same_count_parallel_array_mutation_retries_the_snapshot() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
    )
    mutated = False

    def mutate_after_codes(rva: int, size: int) -> None:
        nonlocal mutated
        if rva == METRICS_RVA and not mutated:
            mutated = True
            mem.set_u16_array(CODES_RVA, [_I, LINE_END])
            mem.on_read = None

    mem.on_read = mutate_after_codes
    event = _reader(mem, max_retries=3).snapshot()
    assert event.sentence == "I"


def test_an_unreadable_region_is_refused_before_reading() -> None:
    # A stale RVA landing in unmapped memory must be a diagnostic, not a
    # partial read: the reader validates each region before reading it.
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
    )
    # Drop the metrics region so validation fails for it.
    del mem.regions[METRICS_RVA]
    with pytest.raises(PlatformError):
        _reader(mem).snapshot()


def test_a_target_that_exits_mid_poll_surfaces_a_platform_error() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
    )

    def die(rva: int, size: int) -> None:
        mem.alive = False

    mem.on_read = die
    with pytest.raises(PlatformError):
        _reader(mem).snapshot()


def test_a_non_finite_render_scale_degrades_to_text_only() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
    )
    mem.set_raw_f32(SCALE_X_RVA, b"\x00\x00\xc0\x7f")  # NaN
    event = _reader(mem).snapshot()
    assert event.sentence == "H"
    assert event.glyphs == ()
    assert event.coordinate_space is None
    assert any("scale" in diagnostic.message for diagnostic in event.diagnostics)


def test_a_non_positive_render_scale_degrades_to_text_only() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
        scale_x=0.0,
    )
    event = _reader(mem).snapshot()
    assert event.sentence == "H"
    assert event.glyphs == ()
    assert event.coordinate_space is None


def test_an_oversized_render_scale_degrades_to_text_only() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
        scale_x=32.0,  # > MAX_RENDER_SCALE (16)
    )
    event = _reader(mem).snapshot()
    assert event.sentence == "H"
    assert event.glyphs == ()
    assert event.coordinate_space is None


def test_geometry_failure_never_suppresses_the_decoded_text() -> None:
    # The authoritative sentence comes from the codes alone. A geometry
    # failure (here: no visible window) must degrade to a text-only event with
    # a diagnostic, never drop the decoded line (D12, coordinate contract).
    mem = _memory_with(
        count=3,
        codes=[_H, _I, LINE_END],
        metrics=[(20, 32, 24, 30), (20, 32, 26, 30), (0, 0, 0, 0)],
        positions=[(100, 200), (124, 200), (0, 0)],
    )
    window = FakeWindowMetrics(available=False)  # GetClientRect will raise
    event = _reader(mem, window).snapshot()
    assert event.sentence == "HI"  # text survives
    assert event.coordinate_space is None  # no coordinate space
    assert event.glyphs == ()  # geometry withheld, not invented
    assert any(d.level in ("warn", "error") for d in event.diagnostics)


def test_a_glyph_dimension_past_the_limit_is_clamped() -> None:
    # A hostile/garbage metric record must not produce an out-of-contract
    # glyph box; oversized dimensions are clamped to MAX_GLYPH_DIMENSION.
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 999999, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
    )
    box = {g.engine_index: g for g in _reader(mem).snapshot().glyphs}[0]
    assert 0 < box.width <= 4096


def test_the_reader_can_shut_down_and_restart_cleanly() -> None:
    mem = _memory_with(
        count=2,
        codes=[_H, LINE_END],
        metrics=[(20, 32, 24, 30), (0, 0, 0, 0)],
        positions=[(0, 0), (0, 0)],
    )
    reader = _reader(mem)
    first = reader.snapshot()
    assert first.sentence == "H"
    reader.close()
    # A closed reader refuses further snapshots until reopened.
    with pytest.raises(RuntimeError):
        reader.snapshot()
    reader.open()
    again = reader.snapshot()
    assert again.sentence == "H"
    reader.close()
