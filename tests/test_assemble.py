from __future__ import annotations

import pytest

from beehook.assemble import BoundedEventQueue, LineAssembler
from beehook.clock import FakeClock
from beehook.hookspec import Assembly
from beehook.model import CapturedEvent, Decoded, Diagnostic, StreamId


STREAM = StreamId("dialogue", "Game.exe+0x1234")


def event(text: str, *, at: float = 0.0) -> tuple[CapturedEvent, Decoded]:
    captured = CapturedEvent(STREAM, text.encode(), "utf-8", at)
    return captured, Decoded(text)


def test_passthrough_commits_each_fragment_immediately() -> None:
    clock = FakeClock(10.0)
    assembler = LineAssembler(clock)

    lines = assembler.push(*event("hello"), Assembly(mode="passthrough", dedupe_consecutive=False))

    assert [line.text for line in lines] == ["hello"]
    assert lines[0].seq == 1
    assert lines[0].t_first_ms == 10.0
    assert lines[0].t_commit_ms == 10.0


def test_debounce_replaces_fragment_and_commits_after_quiet_time() -> None:
    clock = FakeClock()
    assembler = LineAssembler(clock)
    config = Assembly(mode="debounce", idle_ms=50, dedupe_consecutive=False)

    assert assembler.push(*event("A"), config) == ()
    clock.advance(20)
    assert assembler.push(*event("AB"), config) == ()
    clock.advance(49)
    assert assembler.poll() == ()
    clock.advance(1)

    line, = assembler.poll()
    assert line.text == "AB"
    assert line.t_first_ms == 0.0
    assert line.t_commit_ms == 70.0


def test_accumulate_joins_fragments_in_forward_or_reverse_order() -> None:
    for reverse, expected in ((False, "A/B"), (True, "B/A")):
        clock = FakeClock()
        assembler = LineAssembler(clock)
        config = Assembly(
            mode="accumulate",
            idle_ms=10,
            separator="/",
            reverse=reverse,
            dedupe_consecutive=False,
        )
        assembler.push(*event("A"), config)
        assembler.push(*event("B"), config)
        clock.advance(10)

        assert [line.text for line in assembler.poll()] == [expected]


def test_line_and_fragment_count_bounds_force_a_bounded_commit() -> None:
    assembler = LineAssembler(FakeClock(), max_fragments_per_line=2)
    config = Assembly(
        mode="accumulate",
        separator="",
        max_chars=3,
        dedupe_consecutive=False,
    )

    assert assembler.push(*event("ab"), config) == ()
    line, = assembler.push(*event("cd"), config)

    assert line.text == "abc"
    assert {warning.code for warning in line.warnings} == {
        "fragment-limit",
        "line-truncated",
    }


def test_line_commits_as_soon_as_it_reaches_the_character_bound() -> None:
    assembler = LineAssembler(FakeClock())
    config = Assembly(
        mode="accumulate",
        separator="",
        max_chars=3,
        dedupe_consecutive=False,
    )

    assert assembler.push(*event("ab"), config) == ()
    line, = assembler.push(*event("c"), config)

    assert line.text == "abc"
    assert line.warnings == ()


def test_passthrough_is_also_clamped_to_the_line_bound() -> None:
    assembler = LineAssembler(FakeClock())
    config = Assembly(
        mode="passthrough",
        max_chars=3,
        dedupe_consecutive=False,
    )

    line, = assembler.push(*event("abcd"), config)

    assert line.text == "abc"
    assert [warning.code for warning in line.warnings] == ["line-truncated"]


def test_line_limits_use_javascript_utf16_units_without_splitting_scalars() -> None:
    assembler = LineAssembler(FakeClock())
    config = Assembly(
        mode="passthrough",
        max_chars=3,
        dedupe_consecutive=False,
    )

    line, = assembler.push(*event("\U0001f600AB"), config)

    assert line.text == "\U0001f600A"
    assert [warning.code for warning in line.warnings] == ["line-truncated"]


def test_accumulate_commits_at_the_utf16_text_boundary() -> None:
    assembler = LineAssembler(FakeClock())
    config = Assembly(
        mode="accumulate",
        separator="",
        max_chars=3,
        dedupe_consecutive=False,
    )

    assert assembler.push(*event("\U0001f600"), config) == ()
    line, = assembler.push(*event("A"), config)

    assert line.text == "\U0001f600A"
    assert line.warnings == ()


def test_debounce_fragment_count_is_bounded_even_while_values_replace() -> None:
    assembler = LineAssembler(FakeClock(), max_fragments_per_line=2)
    config = Assembly(mode="debounce", dedupe_consecutive=False)

    assert assembler.push(*event("A"), config) == ()
    line, = assembler.push(*event("AB"), config)

    assert line.text == "AB"
    assert [warning.code for warning in line.warnings] == ["fragment-limit"]


def test_dedup_suppresses_only_adjacent_duplicates_inside_idle_window() -> None:
    clock = FakeClock()
    assembler = LineAssembler(clock)
    config = Assembly(mode="passthrough", idle_ms=50, dedupe_consecutive=True)

    assert [line.text for line in assembler.push(*event("same"), config)] == ["same"]
    assert assembler.push(*event("same"), config) == ()
    assert [line.text for line in assembler.push(*event("other"), config)] == ["other"]
    assert [line.text for line in assembler.push(*event("same"), config)] == ["same"]
    clock.advance(50)
    assert [line.text for line in assembler.push(*event("same"), config)] == ["same"]


def test_suppressed_duplicates_do_not_extend_the_dedup_time_boundary() -> None:
    clock = FakeClock()
    assembler = LineAssembler(clock)
    config = Assembly(mode="passthrough", idle_ms=50, dedupe_consecutive=True)

    assert assembler.push(*event("same"), config)
    clock.advance(49)
    assert assembler.push(*event("same"), config) == ()
    clock.advance(1)

    assert [line.text for line in assembler.push(*event("same"), config)] == ["same"]


def test_suppressed_duplicate_resets_pending_line_idle_deadline() -> None:
    clock = FakeClock()
    assembler = LineAssembler(clock)
    config = Assembly(mode="accumulate", idle_ms=50, dedupe_consecutive=True)

    assert assembler.push(*event("same"), config) == ()
    clock.advance(49)
    assert assembler.push(*event("same"), config) == ()
    clock.advance(1)
    assert assembler.poll() == ()
    clock.advance(49)

    assert [line.text for line in assembler.poll()] == ["same"]


def test_config_transition_flushes_old_pending_with_old_metadata_then_keeps_new_event() -> None:
    clock = FakeClock(10.0)
    assembler = LineAssembler(clock)
    old = Assembly(
        mode="accumulate",
        idle_ms=100,
        separator="/",
        reverse=True,
        dedupe_consecutive=True,
    )
    new = Assembly(
        mode="passthrough",
        idle_ms=20,
        separator="",
        reverse=False,
        dedupe_consecutive=True,
    )
    warning = Diagnostic(
        "warn",
        "old-warning",
        "belongs to old line",
        STREAM.hook_id,
        STREAM.call_site,
    )
    first = CapturedEvent(STREAM, b"A", "cp932", 1.0)
    second = CapturedEvent(STREAM, b"B", "utf-8", 2.0)

    assert assembler.push(first, Decoded("A", warnings=(warning,)), old) == ()
    clock.advance(5)
    lines = assembler.push(second, Decoded("B"), new)

    assert [line.text for line in lines] == ["A", "B"]
    assert lines[0].encoding == "cp932"
    assert lines[0].warnings == (warning,)
    assert lines[0].t_first_ms == 10.0
    assert lines[1].encoding == "utf-8"
    assert lines[1].t_first_ms == 15.0


def test_config_transition_resets_dedupe_even_when_no_line_is_pending() -> None:
    clock = FakeClock()
    assembler = LineAssembler(clock)
    old = Assembly(mode="passthrough", idle_ms=100, dedupe_consecutive=True)
    new = Assembly(mode="passthrough", idle_ms=101, dedupe_consecutive=True)

    assert [line.text for line in assembler.push(*event("same"), old)] == ["same"]
    assert [line.text for line in assembler.push(*event("same"), new)] == ["same"]


def test_stream_bound_rejects_new_stream_with_typed_relative_diagnostic() -> None:
    assembler = LineAssembler(FakeClock(), max_streams=1)
    config = Assembly(mode="debounce")
    assembler.push(*event("accepted"), config)
    other = CapturedEvent(StreamId("name", "Game.exe+0x5678"), b"x", "utf-8", 0)

    assert assembler.push(other, Decoded("x"), config) == ()
    diagnostic = assembler.diagnostics[-1]
    assert diagnostic.code == "stream-limit"
    assert diagnostic.call_site == "Game.exe+0x5678"
    assert "0x" not in diagnostic.message


def test_inactive_stream_state_expires_and_releases_capacity() -> None:
    clock = FakeClock()
    assembler = LineAssembler(clock, max_streams=1)
    config = Assembly(mode="passthrough", idle_ms=10, dedupe_consecutive=True)
    assembler.push(*event("first"), config)
    clock.advance(10)
    other = CapturedEvent(StreamId("name"), b"x", "utf-8", 0)

    assert [line.text for line in assembler.push(other, Decoded("x"), config)] == ["x"]


def test_assembler_revalidates_separator_bound_at_its_trust_boundary() -> None:
    assembler = LineAssembler(FakeClock())
    config = Assembly(mode="accumulate", separator="123456789")

    with pytest.raises(ValueError, match="separator"):
        assembler.push(*event("x"), config)


def test_event_queue_has_event_and_byte_bounds() -> None:
    queue = BoundedEventQueue(max_events=1, max_bytes=3)
    first, _ = event("abc")
    second, _ = event("d")

    assert queue.put(first) is None
    diagnostic = queue.put(second)

    assert diagnostic is not None
    assert diagnostic.code == "event-queue-full"
    assert len(queue) == 1
    assert queue.byte_size == 3
    assert queue.get() == first
    assert queue.get() is None
