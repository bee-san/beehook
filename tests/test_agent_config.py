"""Tests for the host-side agent config compiler (agent_config.py).

Pure-Linux tier (plan 10.2): no target process, no Frida. The compiler turns a
host-validated :class:`HookSpec` into the plain-data descriptor the host
prepends as ``globalThis.__BEEHOOK__`` before ``agent/agent.js`` loads (plan
Part 4 "Startup sequence" step 1, Part 5 step 7).

This is the seam between the Python host and the QuickJS agent: the agent never
does offset math into a frame Frida does not build, so the compiler is where the
AGTH negative-offset -> register-name convention (D8) is resolved and where the
descriptor is flattened into the compact field names the callback reads. Because
the config is emitted with ``ensure_ascii=True`` on exactly one prepended line,
the compiler must produce JSON-serialisable, pure-data structures.
"""

from __future__ import annotations

import json

import pytest

from beehook.agent_config import (
    AgentConfigError,
    compile_agent_config,
    compile_hook_descriptor,
)
from beehook.hookspec import HookSpec, validate_hookspec


def _spec(**overrides) -> HookSpec:
    base = dict(
        hook_id="dialogue",
        resolve="signature",
        module="Game.exe",
        pattern="8b ?? 90",
    )
    base.update(overrides)
    spec = HookSpec(**base)
    validate_hookspec(spec)
    return spec


class TestRegisterConvention:
    def test_negative_offset_becomes_a_named_register_source(self):
        d = compile_hook_descriptor(_spec(data_offset=-0x4), arch="ia32")
        assert d["from"] == "reg"
        assert d["reg"] == "eax"
        assert "offset" not in d

    def test_negative_offset_x64_uses_the_8_byte_stride_table(self):
        d = compile_hook_descriptor(_spec(data_offset=-0x8), arch="x64")
        assert d["from"] == "reg"
        assert d["reg"] == "rax"

    def test_positive_offset_stays_a_stack_slot(self):
        d = compile_hook_descriptor(_spec(data_offset=0x8), arch="ia32")
        assert d["from"] == "stack"
        assert d["offset"] == 0x8
        assert "reg" not in d

    def test_zero_offset_is_a_stack_slot_not_a_register(self):
        # data_offset == 0 is a deliberate hook on the entry stack slot, never a
        # register (register slots are strictly negative under the convention).
        d = compile_hook_descriptor(_spec(data_offset=0), arch="ia32")
        assert d["from"] == "stack"
        assert d["offset"] == 0

    def test_register_offset_outside_table_raises(self):
        # -0x44 -> index 16 on ia32 (only 8 registers) must refuse, not read past.
        with pytest.raises(AgentConfigError):
            compile_hook_descriptor(_spec(data_offset=-0x44), arch="ia32")

    def test_unknown_arch_raises(self):
        with pytest.raises(AgentConfigError):
            compile_hook_descriptor(_spec(data_offset=-0x4), arch="arm64")


class TestLengthModes:
    def test_strlen_becomes_scan_with_declared_unit_and_nul_run(self):
        d = compile_hook_descriptor(
            _spec(length_mode="strlen", null_terminators=1, encoding="cp932"),
            arch="ia32",
        )
        assert d["lenMode"] == "scan"
        assert d["unit"] == 1
        assert d["nulRun"] == 1

    def test_utf16_scan_uses_a_two_byte_unit(self):
        d = compile_hook_descriptor(
            _spec(length_mode="strlen", encoding="utf-16-le"), arch="ia32"
        )
        assert d["lenMode"] == "scan"
        assert d["unit"] == 2

    def test_utf16_alias_is_canonicalized_before_unit_selection(self):
        d = compile_hook_descriptor(
            _spec(length_mode="strlen", encoding="utf_16_le"), arch="ia32"
        )

        assert d["encoding"] == "utf-16-le"
        assert d["unit"] == 2

    def test_arg_length_carries_the_signed_length_offset(self):
        d = compile_hook_descriptor(
            _spec(length_mode="arg", length_arg_offset=0xC, encoding="utf-16-le"),
            arch="ia32",
        )
        assert d["lenMode"] == "arg"
        assert d["lenOffset"] == 0xC
        assert d["unit"] == 2

    def test_fixed_length_carries_declared_bytes_and_does_not_scan(self):
        d = compile_hook_descriptor(
            _spec(length_mode="fixed", fixed_bytes=8), arch="ia32"
        )
        assert d["lenMode"] == "fixed"
        assert d["fixedBytes"] == 8

    def test_single_char_hook_becomes_char_mode(self):
        d = compile_hook_descriptor(
            _spec(length_mode="single_char", single_char=True, encoding="cp932"),
            arch="ia32",
        )
        assert d["lenMode"] == "char"


class TestLeadRanges:
    def test_cp932_single_char_carries_dbcs_lead_byte_ranges(self):
        d = compile_hook_descriptor(
            _spec(length_mode="single_char", single_char=True, encoding="cp932"),
            arch="ia32",
        )
        assert [0x81, 0x9F] in d["leadRanges"]
        assert [0xE0, 0xFC] in d["leadRanges"]

    def test_shift_jis_alias_carries_cp932_dbcs_lead_byte_ranges(self):
        d = compile_hook_descriptor(
            _spec(
                length_mode="single_char",
                single_char=True,
                encoding="shift_jis",
            ),
            arch="ia32",
        )

        assert d["encoding"] == "shift_jis"
        assert d["leadRanges"] == [[0x81, 0x9F], [0xE0, 0xFC]]

    def test_utf16_char_has_no_lead_ranges(self):
        d = compile_hook_descriptor(
            _spec(length_mode="single_char", single_char=True, encoding="utf-16-le"),
            arch="ia32",
        )
        assert d.get("leadRanges", []) == []


class TestDerefAndPadding:
    def test_deref_chain_and_padding_are_preserved(self):
        d = compile_hook_descriptor(
            _spec(data_offset=0x4, deref=(0x10, 0x8), padding=0x14), arch="ia32"
        )
        assert d["deref"] == [0x10, 0x8]
        assert d["padding"] == 0x14

    def test_missing_deref_is_an_empty_list(self):
        d = compile_hook_descriptor(_spec(data_offset=0x4), arch="ia32")
        assert d["deref"] == []


class TestResolution:
    def test_hook_carries_its_resolution_module(self):
        assert compile_hook_descriptor(_spec(module="helper.dll"), arch="ia32")[
            "module"
        ] == "helper.dll"

    def test_signature_hook_carries_the_pattern_and_entry_delta(self):
        d = compile_hook_descriptor(
            _spec(resolve="signature", pattern="8b ?? 90", entry_delta=-0x10),
            arch="ia32",
        )
        assert d["via"] == "signature"
        assert d["pattern"] == "8b ?? 90"
        assert d["entryDelta"] == -0x10

    def test_export_hook_carries_the_export_name_and_offset(self):
        spec = HookSpec(
            hook_id="draw",
            resolve="export",
            module="gdi32.dll",
            export="TextOutW",
            export_offset=0x4,
        )
        validate_hookspec(spec)
        d = compile_hook_descriptor(spec, arch="ia32")
        assert d["via"] == "export"
        assert d["export"] == "TextOutW"
        assert d["exportOffset"] == 0x4

    def test_rva_hook_carries_the_rva_as_a_hex_string(self):
        spec = HookSpec(
            hook_id="dialogue",
            resolve="rva",
            module="Game.exe",
            rva=0x4970D,
            has_hash_pin=True,
        )
        validate_hookspec(spec)
        d = compile_hook_descriptor(spec, arch="ia32")
        assert d["via"] == "rva"
        # Emitted as a hex string so QuickJS ptr() math is exact past 2**53.
        assert d["rva"] == "0x4970d"


class TestFullConfig:
    def test_config_has_module_hooks_and_bounds(self):
        cfg = compile_agent_config(
            [_spec(data_offset=-0x4)],
            arch="ia32",
            module="Game.exe",
            max_text_bytes=8192,
        )
        assert cfg["module"] == "Game.exe"
        assert cfg["maxTextBytes"] == 8192
        assert isinstance(cfg["hooks"], list)
        assert cfg["hooks"][0]["id"] == "dialogue"
        assert cfg["hooks"][0]["module"] == "Game.exe"
        assert cfg["hooks"][0]["maxBytes"] == 4096

    def test_config_round_trips_through_ascii_json(self):
        # The host prepends `globalThis.__BEEHOOK__ = <json>;` on one ASCII line.
        cfg = compile_agent_config(
            [_spec(data_offset=-0x4, encoding="cp932")],
            arch="ia32",
            module="Game.exe",
            max_text_bytes=8192,
        )
        line = json.dumps(cfg, ensure_ascii=True)
        assert "\n" not in line
        assert json.loads(line) == cfg

    def test_empty_hook_list_is_refused(self):
        with pytest.raises(AgentConfigError):
            compile_agent_config([], arch="ia32", module="Game.exe", max_text_bytes=8192)

    def test_duplicate_hook_ids_are_refused(self):
        with pytest.raises(AgentConfigError):
            compile_agent_config(
                [_spec(), _spec()],
                arch="ia32",
                module="Game.exe",
                max_text_bytes=8192,
            )

    def test_max_text_bytes_must_be_within_the_hard_ceiling(self):
        with pytest.raises(AgentConfigError):
            compile_agent_config(
                [_spec()], arch="ia32", module="Game.exe", max_text_bytes=70000
            )
