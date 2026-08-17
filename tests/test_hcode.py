"""Tests for the AGTH/Textractor H-code codec (hcode.py).

Pure-Linux tier (plan 10.2): no target process, no Frida. Asserts the H-code
grammar of plan Part 2 parses into the same internal ``HookSpec`` the TOML loader
produces, that round-tripping ``parse -> generate -> parse`` is a fixed point, that
malformed codes RAISE rather than silently yielding ``offset = 0`` (Textractor's
``std::stoi`` behaviour), that ``:split`` is parsed then discarded loudly, and that
``/R`` polling codes are recognised and refused.
"""

from __future__ import annotations

import pytest

from beehook.hcode import HCodeError, generate_hcode, parse_hcode
from beehook.hookspec import HookSpec, validate_hookspec


class TestBasicStringHook:
    def test_parses_minimal_sjis_string_hook(self):
        spec = parse_hcode("/HS@4970D:Game.exe")
        assert isinstance(spec, HookSpec)
        assert spec.resolve == "rva"
        assert spec.module == "Game.exe"
        assert spec.rva == 0x4970D
        assert spec.encoding == "cp932"
        assert spec.length_mode == "strlen"
        assert spec.source == "hcode"

    def test_parsed_spec_passes_bounds_validation(self):
        # An RVA hook needs a hash pin to validate (D6); the ad-hoc H-code path is
        # explicitly "unverified identity", so the spec carries has_hash_pin.
        spec = parse_hcode("/HS@4970D:Game.exe")
        validate_hookspec(spec)


class TestDataTypeLetters:
    def test_Q_is_utf16_string(self):
        spec = parse_hcode("/HQ@4AA:x.exe")
        assert spec.encoding == "utf-16-le"
        assert spec.length_mode == "strlen"
        assert spec.single_char is False
        assert spec.hex_dump is False

    def test_V_is_utf8_string(self):
        spec = parse_hcode("/HV@4AA:x.exe")
        assert spec.encoding == "utf-8"
        assert spec.length_mode == "strlen"

    def test_M_is_utf16_hexdump_string(self):
        spec = parse_hcode("/HM@4AA:x.exe")
        assert spec.encoding == "utf-16-le"
        assert spec.hex_dump is True
        assert spec.length_mode == "strlen"

    def test_A_is_bigendian_single_char_sjis(self):
        spec = parse_hcode("/HA@4AA:x.exe")
        assert spec.single_char is True
        assert spec.big_endian is True
        assert spec.length_mode == "single_char"
        assert spec.encoding == "cp932"

    def test_B_is_single_char_no_byteswap(self):
        spec = parse_hcode("/HB@4AA:x.exe")
        assert spec.single_char is True
        assert spec.big_endian is False
        assert spec.length_mode == "single_char"

    def test_W_is_single_wide_char(self):
        spec = parse_hcode("/HW@4AA:x.exe")
        assert spec.single_char is True
        assert spec.encoding == "utf-16-le"
        assert spec.length_mode == "single_char"

    def test_H_is_single_wide_char_hexdump(self):
        spec = parse_hcode("/HH@4AA:x.exe")
        assert spec.single_char is True
        assert spec.hex_dump is True
        assert spec.encoding == "utf-16-le"

    def test_unknown_letter_raises(self):
        with pytest.raises(HCodeError):
            parse_hcode("/HZ@4AA:x.exe")


class TestOffsetAndDeref:
    def test_positive_data_offset_stored_verbatim(self):
        # AGTH offset is stored as-is: no -4/-8 pushad skew (plan line 600).
        spec = parse_hcode("/HS8@4AA:x.exe")
        assert spec.data_offset == 0x8

    def test_negative_data_offset_is_a_register_slot(self):
        # Negative = register table index; stored verbatim, mapped host-side.
        spec = parse_hcode("/HS-8@4AA:x.exe")
        assert spec.data_offset == -0x8

    def test_single_deref_star(self):
        spec = parse_hcode("/HSC*4@4AA:x.exe")
        assert spec.data_offset == 0xC
        assert spec.deref == (0x4,)

    def test_split_is_parsed_then_discarded(self):
        # :split is recognised, range-checked, then dropped from the semantic
        # spec (v1 identity is (hook id, call site) only); the raw text is kept.
        spec = parse_hcode("/HSC:8@4AA:x.exe")
        assert spec.data_offset == 0xC
        # No split field on HookSpec at all; identity is call-site only.
        assert spec.no_context is False
        assert spec.origin == "/HSC:8@4AA:x.exe"

    def test_split_with_deref_is_discarded_together(self):
        spec = parse_hcode("/HSC*4:8*C@4AA:x.exe")
        assert spec.data_offset == 0xC
        assert spec.deref == (0x4,)  # only the DATA deref survives, not split's

    def test_malformed_offset_raises_not_coerced_to_zero(self):
        # Textractor's std::stoi silently yields 0; we refuse instead.
        with pytest.raises(HCodeError):
            parse_hcode("/HSxy@4AA:x.exe")


class TestModifiers:
    def test_F_full_string_is_passthrough(self):
        spec = parse_hcode("/HSF@4AA:x.exe")
        assert spec.assembly.mode == "passthrough"
        assert spec.assembly.separator == "\n"

    def test_N_no_context_merges_call_sites(self):
        spec = parse_hcode("/HSN@4AA:x.exe")
        assert spec.no_context is True

    def test_null_length_modifier(self):
        spec = parse_hcode("/HS4<@4AA:x.exe")
        assert spec.null_terminators == 4

    def test_codepage_selects_encoding(self):
        spec = parse_hcode("/HS936#@4AA:x.exe")
        assert spec.encoding == "gbk"

    def test_codepage_950_is_cp950(self):
        spec = parse_hcode("/HS950#@4AA:x.exe")
        assert spec.encoding == "cp950"

    def test_unlisted_codepage_is_an_error(self):
        with pytest.raises(HCodeError):
            parse_hcode("/HS437#@4AA:x.exe")

    def test_padding_modifier(self):
        spec = parse_hcode("/HSC+@4AA:x.exe")
        assert spec.padding == 0xC

    def test_combined_modifiers(self):
        # /HQN936#-c*C  → utf16? no: 936 overrides; N no_context; -c reg; *C deref
        spec = parse_hcode("/HQN936#-c*C@4AA:gdi.dll")
        assert spec.no_context is True
        assert spec.encoding == "gbk"
        assert spec.data_offset == -0xC
        assert spec.deref == (0xC,)
        assert spec.module == "gdi.dll"


class TestAddressForms:
    def test_rva_against_named_module(self):
        spec = parse_hcode("/HS@4970D:Game.exe")
        assert spec.resolve == "rva"
        assert spec.rva == 0x4970D
        assert spec.module == "Game.exe"
        assert spec.has_hash_pin is True

    def test_rva_without_module_leaves_module_blank_for_main(self):
        spec = parse_hcode("/HS@4970D")
        assert spec.resolve == "rva"
        assert spec.rva == 0x4970D
        assert spec.module == ""

    def test_module_and_function_is_export_resolve(self):
        spec = parse_hcode("/HS@0:gdi32.dll:TextOutA")
        assert spec.resolve == "export"
        assert spec.module == "gdi32.dll"
        assert spec.export == "TextOutA"
        assert spec.export_offset == 0


class TestRefusals:
    def test_R_polling_code_is_refused(self):
        with pytest.raises(HCodeError) as exc:
            parse_hcode("/RS@4AA")
        assert "polling" in str(exc.value).lower()

    def test_empty_code_raises(self):
        with pytest.raises(HCodeError):
            parse_hcode("")

    def test_garbage_raises(self):
        with pytest.raises(HCodeError):
            parse_hcode("not a hook code")


class TestLegacySuffixStripping:
    def test_trailing_options_after_second_slash_are_dropped(self):
        spec = parse_hcode("/HQN936#-c*C@4AA:gdi.dll /KF")
        assert spec.module == "gdi.dll"
        assert spec.encoding == "gbk"


class TestGenerate:
    def test_generate_emits_rva_module_form(self):
        code = generate_hcode(parse_hcode("/HS@4970D:Game.exe"))
        assert "@4970d" in code.lower()
        assert code.lower().endswith(":game.exe")
        assert "/HS" in code

    def test_generate_never_emits_bare_absolute_address(self):
        # Even an RVA-with-no-module round-trips; module stays empty, no leading
        # absolute address is invented.
        code = generate_hcode(parse_hcode("/HS@4970D"))
        spec2 = parse_hcode(code)
        assert spec2.rva == 0x4970D
        assert spec2.module == ""

    def test_generate_export_form(self):
        code = generate_hcode(parse_hcode("/HS@0:gdi32.dll:TextOutA"))
        spec2 = parse_hcode(code)
        assert spec2.resolve == "export"
        assert spec2.module == "gdi32.dll"
        assert spec2.export == "TextOutA"


class TestRoundTripCorpus:
    """parse -> generate -> parse is a fixed point for every supported code."""

    CORPUS = [
        "/HS@4970D:Game.exe",
        "/HS@4970D",
        "/HQ@4AA:x.exe",
        "/HV@4AA:x.exe",
        "/HM@4AA:x.exe",
        "/HA@4AA:x.exe",
        "/HB@4AA:x.exe",
        "/HW@4AA:x.exe",
        "/HH@4AA:x.exe",
        "/HS8@4AA:x.exe",          # positive stack offset
        "/HS-8@4AA:x.exe",         # negative register offset
        "/HSC*4@4AA:x.exe",        # deref
        "/HSN@4AA:x.exe",          # no_context
        "/HS4<@4AA:x.exe",         # null_terminators
        "/HS936#@4AA:x.exe",       # codepage
        "/HS950#@4AA:x.exe",
        "/HSC+@4AA:x.exe",         # padding
        "/HQN936#-c*C@4AA:gdi.dll",  # combined
        "/HSC:8@4AA:x.exe",        # split (discarded, raw kept)
        "/HSC*4:8*C@4AA:x.exe",    # split with deref
        "/HS@0:gdi32.dll:TextOutA",  # export
    ]

    @pytest.mark.parametrize("code", CORPUS)
    def test_parse_generate_parse_is_a_fixed_point(self, code):
        spec1 = parse_hcode(code)
        regenerated = generate_hcode(spec1)
        spec2 = parse_hcode(regenerated)
        # Provenance (origin/source) differs because origin holds the *typed* text;
        # compare every semantic field instead.
        assert _semantic(spec1) == _semantic(spec2), (
            f"{code!r} -> {regenerated!r} not a fixed point"
        )

    @pytest.mark.parametrize("code", CORPUS)
    def test_generate_output_reparses(self, code):
        # Generated codes must themselves be valid input.
        regenerated = generate_hcode(parse_hcode(code))
        parse_hcode(regenerated)  # must not raise


def _semantic(spec):
    """The identity-bearing fields, ignoring provenance (origin/source)."""
    from dataclasses import replace as _replace
    return _replace(spec, origin="", source="profile", hook_id="")


class TestRegisterConvention:
    """The signed data_offset convention is documented and frozen (D8)."""

    def test_negative_offset_maps_to_x86_register_index(self):
        # x86: index (-(off+4)/4)-1 over [eax,ecx,edx,ebx,esp,ebp,esi,edi].
        from beehook.hcode import register_for_offset
        assert register_for_offset(-0x4, "ia32") == "eax"
        assert register_for_offset(-0x8, "ia32") == "ecx"
        assert register_for_offset(-0xC, "ia32") == "edx"
        assert register_for_offset(-0x20, "ia32") == "edi"

    def test_negative_offset_maps_to_x64_register_index(self):
        # x64: index (-(off+8)/8)-1 over the 16 r* registers in ModRM order.
        from beehook.hcode import register_for_offset
        assert register_for_offset(-0x8, "x64") == "rax"
        assert register_for_offset(-0x10, "x64") == "rcx"
        assert register_for_offset(-0x18, "x64") == "rdx"

    def test_positive_offset_is_not_a_register(self):
        from beehook.hcode import register_for_offset
        assert register_for_offset(0x8, "ia32") is None
        assert register_for_offset(0x0, "x64") is None

    def test_out_of_table_register_index_raises(self):
        from beehook.hcode import register_for_offset
        with pytest.raises(HCodeError):
            register_for_offset(-0x100, "ia32")
