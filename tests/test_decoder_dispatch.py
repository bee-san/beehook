"""Host-side ``decoder:`` dispatch: import a profile decoder and call it.

The plan (Part 8, M8) specifies one pure host-side function per profile —
``decode(payload, tables, ctx) -> Decoded`` — selected by the encoding label
``decoder:<file>``. ``decode.py`` resolves the label, parses the profile's
charset / override / compound tables once, imports the module, and calls it.
A raised exception costs one line and a counted diagnostic, never a crash.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

import beehook.decode as decode_module
import beehook.profile as profile_module
from beehook.decode import (
    DecodeContext,
    Decoder,
    DecoderError,
    ProfileDecoder,
    Tables,
    load_charset_tables,
    load_profile_decoder,
    load_table_codec,
)
from beehook.diagnostics import DiagnosticSink
from beehook.model import (
    CapturedEvent,
    Decoded,
    Diagnostic,
    GlyphMeasurement,
    StreamId,
)


def _write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8")


def _charset_dir(tmp_path: Path) -> Path:
    # Synthetic 7-entry table (' ABCDE') plus one PUA slot for the compound case,
    # exactly the readable pattern the upstream decoder tests use.
    _write(tmp_path, "charset.txt", "\n".join(
        [
            "0000= ",
            "0001=A",
            "0002=B",
            "0003=C",
            "0004=D",
            "0005=E",
            "E000=?",  # overridden below
        ]
    ) + "\n")
    _write(tmp_path, "overrides.txt", "E000=Z\n")
    _write(tmp_path, "compound.map", "[E000]=CD\n[E001-E002]=X\n")
    return tmp_path


def test_load_charset_tables_parses_indices_ranges_and_overrides(tmp_path: Path) -> None:
    tables = load_charset_tables(_charset_dir(tmp_path))

    assert isinstance(tables, Tables)
    assert tables.charset[0x0001] == "A"
    assert tables.charset[0x0000] == " "
    # An override replaces the flat-table character for that slot.
    assert tables.charset[0xE000] == "Z"
    # Compound expansion is keyed by CHARACTER (post charset lookup), and ranges
    # expand to one entry per code point.
    assert tables.compounds["Z"] == "CD"
    assert tables.compounds["\ue001"] == "X"
    assert tables.compounds["\ue002"] == "X"


def test_load_profile_decoder_imports_and_calls_the_pure_function(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "decoder.py",
        "from beehook.model import Decoded\n"
        "def decode(payload, tables, ctx):\n"
        "    return Decoded(text=payload.decode('ascii'))\n",
    )
    decoder = load_profile_decoder(tmp_path, "decoder.py")

    assert isinstance(decoder, ProfileDecoder)
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py")
    result = decoder.decode(b"hello", Tables(), ctx)
    assert isinstance(result, Decoded)
    assert result.text == "hello"


def test_decoder_dispatches_decoder_encoding_through_the_profile(tmp_path: Path) -> None:
    _write(tmp_path, "charset.txt", "0001=A\n")
    _write(
        tmp_path,
        "decoder.py",
        "from beehook.model import Decoded\n"
        "def decode(payload, tables, ctx):\n"
        "    return Decoded(text=tables.charset[payload[0]])\n",
    )
    captured = CapturedEvent(
        StreamId("dialogue"), b"\x01", "decoder:decoder.py", 0.0
    )
    result = Decoder(profile_dir=tmp_path).decode(captured)
    assert result is not None
    assert result.text == "A"


def test_decoder_dispatches_greedy_table_encoding_from_the_profile(tmp_path: Path) -> None:
    _write(tmp_path, "game.tbl", "41=A\n8140=IDEOGRAPHIC SPACE\n")
    captured = CapturedEvent(
        StreamId("dialogue"), b"\x41\x81\x40", "table:game.tbl", 0.0
    )

    result = Decoder(profile_dir=tmp_path).decode(captured)

    assert result is not None
    assert result.text == "AIDEOGRAPHIC SPACE"


def test_table_encoding_uses_codec_fallback_and_caches_the_loaded_table(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "game.tbl", "01=<WAIT>\n")
    decoder = Decoder(profile_dir=tmp_path)
    captured = CapturedEvent(
        StreamId("dialogue"),
        b"\x01" + "日".encode("cp932"),
        "table:game.tbl|cp932",
        0.0,
    )

    first = decoder.decode(captured)
    (tmp_path / "game.tbl").unlink()
    second = decoder.decode(captured)

    assert first is not None
    assert second is not None
    assert first.text == second.text == "<WAIT>日"


def test_table_fallback_does_not_split_a_multibyte_character(tmp_path: Path) -> None:
    _write(tmp_path, "game.tbl", "40=<CONTROL>\n")
    captured = CapturedEvent(
        StreamId("dialogue"),
        b"\x81\x40",
        "table:game.tbl|cp932",
        0.0,
    )

    result = Decoder(profile_dir=tmp_path).decode(captured)

    assert result is not None
    assert result.text == "\u3000"
    assert result.warnings == ()


def test_table_cp932_fallback_preserves_a_split_character_across_events(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "game.tbl", "01=<WAIT>\n")
    decoder = Decoder(profile_dir=tmp_path)
    stream = StreamId("dialogue", "Game.exe+0x20")

    lead = decoder.decode(
        CapturedEvent(stream, b"\x93", "table:game.tbl|cp932", 0.0)
    )
    trail = decoder.decode(
        CapturedEvent(stream, b"\xfa", "table:game.tbl|cp932", 1.0)
    )

    assert lead is None
    assert trail is not None
    assert trail.text == "\u65e5"
    assert trail.warnings == ()


def test_table_code_without_fallback_is_preserved_across_events(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "game.tbl", "8140=IDEOGRAPHIC SPACE\n")
    decoder = Decoder(profile_dir=tmp_path)
    stream = StreamId("dialogue", "Game.exe+0x20")

    lead = decoder.decode(
        CapturedEvent(stream, b"\x81", "table:game.tbl", 0.0)
    )
    trail = decoder.decode(
        CapturedEvent(stream, b"\x40", "table:game.tbl", 1.0)
    )

    assert lead is None
    assert trail is not None
    assert trail.text == "IDEOGRAPHIC SPACE"
    assert trail.warnings == ()


def test_greedy_table_prefix_waits_for_a_possible_longer_code(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "game.tbl", "81=SHORT\n8140=LONG\n")
    decoder = Decoder(profile_dir=tmp_path)
    stream = StreamId("dialogue", "Game.exe+0x20")

    lead = decoder.decode(
        CapturedEvent(stream, b"\x81", "table:game.tbl", 0.0)
    )
    trail = decoder.decode(
        CapturedEvent(stream, b"\x40", "table:game.tbl", 1.0)
    )

    assert lead is None
    assert trail is not None
    assert trail.text == "LONG"
    assert trail.warnings == ()


def test_unmapped_fixed_width_code_is_stable_when_split_across_events(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "game.tbl", "0001=A\n")
    decoder = Decoder(profile_dir=tmp_path)
    stream = StreamId("dialogue", "Game.exe+0x20")

    lead = decoder.decode(
        CapturedEvent(stream, b"\x12", "table:game.tbl", 0.0)
    )
    trail = decoder.decode(
        CapturedEvent(stream, b"\x34", "table:game.tbl", 1.0)
    )

    assert lead is None
    assert trail is not None
    assert trail.text == "(#1234)"
    assert [warning.code for warning in trail.warnings] == ["table-unmapped"]


def test_table_value_expansion_is_bounded_before_joining(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decode_module, "MAX_DECODED_TEXT_UTF16_UNITS", 10)
    _write(tmp_path, "game.tbl", "41=AB\n")
    accepted = Decoder(profile_dir=tmp_path).decode(
        CapturedEvent(StreamId("dialogue"), b"A" * 5, "table:game.tbl", 0.0)
    )
    decoder = Decoder(profile_dir=tmp_path)

    result = decoder.decode(
        CapturedEvent(StreamId("dialogue"), b"A" * 6, "table:game.tbl", 0.0)
    )

    assert accepted is not None and accepted.text == "AB" * 5
    assert result is None
    assert [item.code for item in decoder.diagnostics] == ["decode.failed"]


def test_table_fallback_state_is_per_stream_and_reset_by_flush(tmp_path: Path) -> None:
    _write(tmp_path, "game.tbl", "01=<WAIT>\n")
    decoder = Decoder(profile_dir=tmp_path)
    first = StreamId("dialogue", "Game.exe+0x20")
    second = StreamId("dialogue", "Game.exe+0x30")

    assert decoder.decode(
        CapturedEvent(first, b"\x93", "table:game.tbl|cp932", 0.0)
    ) is None
    assert decoder.decode(
        CapturedEvent(second, b"\x93", "table:game.tbl|cp932", 0.0)
    ) is None
    first_result = decoder.decode(
        CapturedEvent(first, b"\xfa", "table:game.tbl|cp932", 1.0)
    )
    assert first_result is not None and first_result.text == "\u65e5"

    assert [warning.code for warning in decoder.flush(second)] == [
        "incomplete-character"
    ]
    assert decoder.decode(
        CapturedEvent(second, b"\x93", "table:game.tbl|cp932", 2.0)
    ) is None
    second_result = decoder.decode(
        CapturedEvent(second, b"\xfa", "table:game.tbl|cp932", 3.0)
    )
    assert second_result is not None and second_result.text == "\u65e5"


def test_table_fallback_pending_stream_count_is_bounded(tmp_path: Path) -> None:
    _write(tmp_path, "game.tbl", "01=<WAIT>\n")
    decoder = Decoder(profile_dir=tmp_path, max_pending_streams=1)
    first = StreamId("dialogue", "Game.exe+0x20")
    second = StreamId("dialogue", "Game.exe+0x30")

    assert decoder.decode(
        CapturedEvent(first, b"\x93", "table:game.tbl|cp932", 0.0)
    ) is None
    overflow = decoder.decode(
        CapturedEvent(second, b"\x93", "table:game.tbl|cp932", 0.0)
    )

    assert overflow is not None
    assert overflow.text == "\ufffd"
    assert [warning.code for warning in overflow.warnings] == [
        "decoder-state-limit"
    ]


def test_unmapped_fixed_width_table_codes_are_visible_and_bounded(tmp_path: Path) -> None:
    _write(tmp_path, "game.tbl", "0001=A\n")
    stream = StreamId("dialogue")
    decoder = Decoder(profile_dir=tmp_path)
    captured = CapturedEvent(
        stream, b"\x00\x01\x12\x34\xff", "table:game.tbl", 0.0
    )

    result = decoder.decode(captured)

    assert result is not None
    assert result.text == "A(#1234)"
    assert [warning.code for warning in result.warnings] == ["table-unmapped"]
    assert [warning.code for warning in decoder.flush(stream)] == [
        "incomplete-character"
    ]


def test_table_range_expansion_has_an_aggregate_entry_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decode_module, "_MAX_CHARSET_ENTRIES", 2)
    _write(tmp_path, "game.tbl", "[00-01]=A\n[02-02]=B\n")

    with pytest.raises(DecoderError, match="range|entries|large"):
        load_table_codec(tmp_path, "table:game.tbl")


def test_charset_cap_is_applied_after_base_and_override_union(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decode_module, "_MAX_CHARSET_ENTRIES", 2)
    _write(tmp_path, "charset.txt", "0001=A\n0002=B\n")
    _write(tmp_path, "overrides.txt", "0003=C\n")

    with pytest.raises(DecoderError, match="large|entries|charset"):
        load_charset_tables(tmp_path, compounds=None)


def test_charset_override_replacement_does_not_increase_the_aggregate_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(decode_module, "_MAX_CHARSET_ENTRIES", 2)
    _write(tmp_path, "charset.txt", "0001=A\n0002=B\n")
    _write(tmp_path, "overrides.txt", "0002=Z\n")

    tables = load_charset_tables(tmp_path, compounds=None)

    assert dict(tables.charset) == {1: "A", 2: "Z"}


def test_profile_decoder_failure_is_sanitized_reported_once_and_next_event_continues(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "charset.txt", "0001=A\n")
    _write(
        tmp_path,
        "decoder.py",
        "from beehook.model import Decoded\n"
        "def decode(payload, tables, ctx):\n"
        "    if payload == b'bad':\n"
        "        raise RuntimeError('secret 0xdeadbeef')\n"
        "    return Decoded(text=payload.decode('ascii'))\n",
    )
    sink = DiagnosticSink()
    decoder = Decoder(profile_dir=tmp_path, diagnostic_sink=sink)
    bad = CapturedEvent(StreamId("dialogue"), b"bad", "decoder:decoder.py", 0.0)
    good = CapturedEvent(StreamId("dialogue"), b"good", "decoder:decoder.py", 1.0)

    assert decoder.decode(bad) is None
    assert decoder.decode(bad) is None
    result = decoder.decode(good)

    assert result is not None
    assert result.text == "good"
    assert sink.count("decode.failed", hook_id="dialogue") == 2
    assert len(sink.emitted()) == 1
    diagnostic = sink.emitted()[0]
    assert diagnostic.code == "decode.failed"
    assert "secret" not in diagnostic.message
    assert "0xdeadbeef" not in diagnostic.message


class _SecretValue:
    def __repr__(self) -> str:
        return "secret-value-0xdeadbeef"


class _DecodedSubclass(Decoded):
    pass


@pytest.mark.parametrize(
    "malformed",
    [
        Decoded(text=_SecretValue()),  # type: ignore[arg-type]
        Decoded(text="x" * 100_001),
        Decoded(text="\ud800"),
        Decoded(text="ok", glyph_text=[]),  # type: ignore[arg-type]
        Decoded(text="ok", glyph_text=(_SecretValue(),)),  # type: ignore[arg-type]
        Decoded(
            text="ok",
            glyph_text=(
                GlyphMeasurement(
                    engine_index=True, x=0, y=0, width=0, height=0, text="x"
                ),
            ),
        ),
        Decoded(
            text="ok",
            glyph_text=(
                GlyphMeasurement(
                    engine_index=0,
                    x=float("nan"),  # type: ignore[arg-type]
                    y=0,
                    width=0,
                    height=0,
                    text="x",
                ),
            ),
        ),
        Decoded(
            text="ok",
            glyph_text=(
                GlyphMeasurement(
                    engine_index=0, x=0, y=0, width=4097, height=0, text="x"
                ),
            ),
        ),
        Decoded(
            text="ok",
            glyph_text=(
                GlyphMeasurement(
                    engine_index=0,
                    x=0,
                    y=0,
                    width=0,
                    height=0,
                    text="\U0001f600" * 17,
                ),
            ),
        ),
        Decoded(
            text="ok",
            glyph_text=(
                GlyphMeasurement(
                    engine_index=0, x=32769, y=0, width=0, height=0, text="x"
                ),
            ),
        ),
        Decoded(text="ok", warnings=[]),  # type: ignore[arg-type]
        Decoded(text="ok", warnings=(_SecretValue(),)),  # type: ignore[arg-type]
        Decoded(
            text="ok",
            warnings=tuple(
                Diagnostic("warn", "profile-warning", "x")
                for _ in range(257)
            ),
        ),
        Decoded(
            text="ok",
            warnings=(
                Diagnostic(  # type: ignore[arg-type]
                    "fatal",
                    "profile-warning",
                    "x",
                ),
            ),
        ),
        Decoded(
            text="ok",
            warnings=(
                Diagnostic(
                    "warn",
                    "profile-warning",
                    "x",
                    "dialogue",
                    "0xdeadbeef",
                ),
            ),
        ),
        _DecodedSubclass("ok"),
    ],
    ids=[
        "text-type",
        "text-bound",
        "text-surrogate",
        "glyph-container-type",
        "glyph-type",
        "engine-index-type",
        "coordinate-type",
        "dimension-bound",
        "glyph-text-utf16-bound",
        "coordinate-bound",
        "warning-container-type",
        "warning-type",
        "warning-count-bound",
        "warning-level",
        "warning-call-site",
        "decoded-exact-type",
    ],
)
def test_malformed_profile_decoded_output_drops_only_that_event_without_leaking(
    tmp_path: Path,
    malformed: Decoded,
) -> None:
    calls = iter((malformed, Decoded("recovered")))
    profile_decoder = ProfileDecoder("bad.py", lambda payload, tables, ctx: next(calls))
    decoder = Decoder(profile_dir=tmp_path)
    decoder._profile_decoders["bad.py"] = (profile_decoder, Tables())
    event = CapturedEvent(
        StreamId("dialogue", "Game.exe+0x20"),
        b"x",
        "decoder:bad.py",
        0.0,
    )

    assert decoder.decode(event) is None
    recovered = decoder.decode(event)

    assert recovered is not None
    assert recovered.text == "recovered"
    assert [item.code for item in decoder.diagnostics] == ["decode.failed"]
    rendered = repr(decoder.diagnostics)
    assert "secret-value" not in rendered
    assert "0xdeadbeef" not in rendered


def test_profile_decoded_utf16_boundaries_accept_exact_limits() -> None:
    result = Decoded(
        text="\U0001f600" * 50_000,
        glyph_text=(
            GlyphMeasurement(
                engine_index=1999,
                x=-32768,
                y=32768,
                width=0,
                height=4096,
                text="\U0001f600" * 16,
            ),
        ),
        warnings=(
            Diagnostic(
                "warn",
                "profile-warning",
                "bounded warning",
                "dialogue",
                "Game.exe+0x20",
            ),
        ),
    )
    decoder = ProfileDecoder("boundary.py", lambda payload, tables, ctx: result)

    assert decoder.decode(b"x", Tables(), DecodeContext("dialogue", "decoder:x")) is result


@pytest.mark.parametrize("kind", ["table", "decoder"])
@pytest.mark.parametrize("failure", ["missing", "malformed", "oversized"])
def test_profile_resource_load_failure_is_contained_per_event_and_can_recover(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    failure: str,
) -> None:
    if kind == "table":
        encoding = "table:game.tbl|cp932"
        resource = tmp_path / "game.tbl"
        valid = "41=A\n"
        malformed = "not a table entry\n"
        monkeypatch.setattr(
            decode_module, "_MAX_TABLE_RESOURCE_BYTES", 32, raising=False
        )
        oversized = "41=" + "A" * 64 + "\n"
    else:
        encoding = "decoder:decoder.py"
        resource = tmp_path / "decoder.py"
        _write(tmp_path, "charset.txt", "0001=A\n")
        valid = (
            "from beehook.model import Decoded\n"
            "def decode(payload, tables, ctx): return Decoded('A')\n"
        )
        malformed = "def decode(:\n"
        monkeypatch.setattr(
            decode_module, "_MAX_PROFILE_DECODER_BYTES", 128, raising=False
        )
        oversized = "#" * 129

    if failure == "malformed":
        resource.write_text(malformed, encoding="utf-8")
    elif failure == "oversized":
        resource.write_text(oversized, encoding="utf-8")

    decoder = Decoder(profile_dir=tmp_path)
    event = CapturedEvent(StreamId("dialogue"), b"A", encoding, 0.0)
    assert decoder.decode(event) is None
    assert [item.code for item in decoder.diagnostics] == ["decode.failed"]

    resource.write_text(valid, encoding="utf-8")
    recovered = decoder.decode(event)
    assert recovered is not None
    assert recovered.text == "A"


def test_profile_decoder_import_failure_is_contained(tmp_path: Path) -> None:
    _write(tmp_path, "charset.txt", "0001=A\n")
    _write(tmp_path, "decoder.py", "raise RuntimeError('secret import detail')\n")
    decoder = Decoder(profile_dir=tmp_path)
    captured = CapturedEvent(
        StreamId("dialogue"), b"\x01", "decoder:decoder.py", 0.0
    )

    assert decoder.decode(captured) is None
    assert [diagnostic.code for diagnostic in decoder.diagnostics] == ["decode.failed"]
    assert "secret" not in decoder.diagnostics[0].message


def test_decoder_encoding_requires_profile_context() -> None:
    captured = CapturedEvent(
        StreamId("dialogue"), b"\x01", "decoder:decoder.py", 0.0
    )
    with pytest.raises(ValueError, match="profile"):
        Decoder().decode(captured)


def test_profile_decoder_missing_decode_function_is_refused(tmp_path: Path) -> None:
    _write(tmp_path, "decoder.py", "x = 1\n")
    with pytest.raises(ValueError, match="decode"):
        load_profile_decoder(tmp_path, "decoder.py")


def test_profile_decoder_result_type_is_enforced(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "decoder.py",
        "def decode(payload, tables, ctx):\n    return 'not a Decoded'\n",
    )
    decoder = load_profile_decoder(tmp_path, "decoder.py")
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py")
    with pytest.raises(TypeError, match="Decoded"):
        decoder.decode(b"x", Tables(), ctx)


def test_profile_decoder_path_cannot_escape_the_profile(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_decoder.py"
    _write(outside.parent, outside.name, "def decode(payload, tables, ctx):\n    return None\n")
    with pytest.raises(ValueError, match="path|profile|symlink"):
        load_profile_decoder(tmp_path, "../outside_decoder.py")


def test_profile_decoder_symlink_is_refused(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside_decoder.py"
    _write(outside.parent, outside.name, "def decode(payload, tables, ctx):\n    return None\n")
    (tmp_path / "decoder.py").symlink_to(outside)
    with pytest.raises(ValueError, match="path|profile|symlink"):
        load_profile_decoder(tmp_path, "decoder.py")


@pytest.mark.parametrize("kind", ["decoder", "table"])
def test_resource_loader_rejects_a_symlinked_profile_ancestor(
    tmp_path: Path,
    kind: str,
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    if kind == "decoder":
        _write(
            real,
            "decoder.py",
            "from beehook.model import Decoded\n"
            "def decode(payload, tables, ctx): return Decoded('ok')\n",
        )
        load = lambda: load_profile_decoder(linked, "decoder.py")
    else:
        _write(real, "game.tbl", "41=A\n")
        load = lambda: load_table_codec(linked, "table:game.tbl")

    with pytest.raises(DecoderError, match="symbolic link|reparse"):
        load()


@pytest.mark.parametrize("kind", ["decoder", "table"])
def test_resource_swap_to_symlink_during_open_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    if kind == "decoder":
        name = "decoder.py"
        content = (
            "from beehook.model import Decoded\n"
            "def decode(payload, tables, ctx): return Decoded('ok')\n"
        )
        load = lambda: load_profile_decoder(tmp_path, name)
    else:
        name = "game.tbl"
        content = "41=A\n"
        load = lambda: load_table_codec(tmp_path, f"table:{name}")
    _write(tmp_path, name, content)
    outside = tmp_path.parent / f"outside-{name}"
    _write(outside.parent, outside.name, content)
    resource = tmp_path / name
    real_open = os.open
    raced = False

    def racing_open(
        path: str | bytes,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal raced
        if not raced and Path(os.fsdecode(path)).name == name:
            raced = True
            resource.unlink()
            resource.symlink_to(outside)
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(profile_module.os, "open", racing_open)

    with pytest.raises(DecoderError, match="symbolic link|reparse|changed"):
        load()


def test_aggregate_charset_range_expansion_is_bounded(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "charset.txt",
        "[000000-0fffff]=A\n[100000-100000]=B\n",
    )
    with pytest.raises(ValueError, match="large|range|entries"):
        load_charset_tables(tmp_path, overrides=None, compounds=None)


def test_decode_context_carries_geometry_entries() -> None:
    glyphs = (GlyphMeasurement(engine_index=0, x=1, y=2, width=3, height=4),)
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py", glyphs=glyphs)
    assert ctx.glyphs == glyphs
    # Default is no geometry.
    assert DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py").glyphs == ()
