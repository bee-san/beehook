"""Tests for the internal hook descriptor and its bounds validator (hookspec.py).

This is the untrusted-input surface downstream: a HookSpec must be fully
bounds-checked before it is used to install a hook (plan Part 2/5, D16).
"""

from __future__ import annotations

import pytest

from beehook.hookspec import Assembly, HookSpec, HookSpecError, validate_hookspec


def _minimal(**over):
    base = dict(hook_id="dialogue", resolve="signature", module="Game.exe",
                pattern="55 8b ec")
    base.update(over)
    return HookSpec(**base)


def _with_integer_field(name: str, value: object) -> HookSpec:
    if name == "rva":
        return HookSpec(
            hook_id="dialogue",
            resolve="rva",
            module="Game.exe",
            rva=value,
            has_hash_pin=True,
        )
    if name == "export_offset":
        return HookSpec(
            hook_id="dialogue",
            resolve="export",
            module="Game.exe",
            export="TextOut",
            export_offset=value,
        )
    if name == "length_arg_offset":
        return _minimal(length_mode="arg", length_arg_offset=value)
    if name == "fixed_bytes":
        return _minimal(length_mode="fixed", fixed_bytes=value)
    if name == "deref":
        return _minimal(deref=(value,))
    if name == "filter_accepted":
        return _minimal(filter_accepted=(value,))
    if name == "assembly_idle_ms":
        return _minimal(assembly=Assembly(idle_ms=value))
    if name == "assembly_max_chars":
        return _minimal(assembly=Assembly(max_chars=value))
    return _minimal(**{name: value})


@pytest.mark.parametrize("bad_value", [True, 1.5], ids=["bool", "float"])
@pytest.mark.parametrize(
    "field_name",
    [
        "entry_delta",
        "rva",
        "export_offset",
        "data_offset",
        "deref",
        "padding",
        "length_arg_offset",
        "fixed_bytes",
        "null_terminators",
        "max_bytes",
        "filter_mode_arg",
        "filter_accepted",
        "min_chars",
        "assembly_idle_ms",
        "assembly_max_chars",
    ],
)
def test_target_driving_integer_fields_reject_bool_and_float(
    field_name: str, bad_value: object
) -> None:
    with pytest.raises(HookSpecError):
        validate_hookspec(_with_integer_field(field_name, bad_value))


class TestValidResolves:
    def test_signature_hookspec_validates(self):
        spec = _minimal()
        validate_hookspec(spec)  # no raise

    def test_export_hookspec_validates(self):
        spec = HookSpec(hook_id="gdi", resolve="export", module="gdi32.dll",
                        export="GetGlyphOutlineA")
        validate_hookspec(spec)

    def test_rva_hookspec_with_hash_pin_validates(self):
        spec = HookSpec(hook_id="speaker", resolve="rva", module="Game.exe",
                        rva=0x1a2b40, has_hash_pin=True)
        validate_hookspec(spec)


class TestResolveConstraints:
    def test_signature_without_pattern_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(pattern=None))

    def test_export_without_export_name_rejected(self):
        spec = HookSpec(hook_id="x", resolve="export", module="m.dll")
        with pytest.raises(HookSpecError):
            validate_hookspec(spec)

    def test_rva_without_hash_pin_rejected(self):
        # Fixed RVA on an unpinned build reads plausible garbage (D6).
        spec = HookSpec(hook_id="x", resolve="rva", module="Game.exe",
                        rva=0x1000, has_hash_pin=False)
        with pytest.raises(HookSpecError):
            validate_hookspec(spec)

    def test_rva_hash_pin_must_be_an_actual_boolean(self):
        spec = HookSpec(
            hook_id="x",
            resolve="rva",
            module="Game.exe",
            rva=0x1000,
            has_hash_pin="false",
        )

        with pytest.raises(HookSpecError, match="has_hash_pin.*boolean"):
            validate_hookspec(spec)

    def test_rva_without_rva_value_rejected(self):
        spec = HookSpec(hook_id="x", resolve="rva", module="Game.exe",
                        has_hash_pin=True)
        with pytest.raises(HookSpecError):
            validate_hookspec(spec)

    @pytest.mark.parametrize("rva", [-1, 0x1_0000_0000_0000])
    def test_rva_must_be_a_bounded_module_offset(self, rva):
        spec = HookSpec(hook_id="x", resolve="rva", module="Game.exe",
                        rva=rva, has_hash_pin=True)
        with pytest.raises(HookSpecError):
            validate_hookspec(spec)

    def test_unknown_resolve_mode_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(resolve="guess"))


class TestEntryDelta:
    def test_entry_delta_in_range_ok(self):
        validate_hookspec(_minimal(entry_delta=0x100))
        validate_hookspec(_minimal(entry_delta=-0x100))

    def test_entry_delta_out_of_range_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(entry_delta=0x401))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(entry_delta=-0x401))

    def test_entry_delta_nonzero_only_for_signature(self):
        spec = HookSpec(hook_id="x", resolve="export", module="m.dll",
                        export="E", entry_delta=4)
        with pytest.raises(HookSpecError):
            validate_hookspec(spec)


class TestOffsetsAndBounds:
    def test_data_offset_magnitude_capped(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(data_offset=0x1001))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(data_offset=-0x1001))

    def test_deref_length_capped(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(deref=(0x10, 0x10, 0x10, 0x10, 0x10)))

    def test_deref_element_capped(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(deref=(0x10001,)))

    def test_max_bytes_range(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(max_bytes=0))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(max_bytes=65537))

    def test_null_terminators_range(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(null_terminators=0))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(null_terminators=5))

    def test_padding_range(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(padding=-1))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(padding=4097))

    def test_unknown_encoding_is_rejected(self):
        with pytest.raises(HookSpecError, match="encoding"):
            validate_hookspec(_minimal(encoding="not-a-real-python-codec"))


class TestLengthMode:
    def test_arg_mode_requires_offset(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(length_mode="arg", length_arg_offset=None))

    def test_fixed_mode_requires_bytes(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(length_mode="fixed", fixed_bytes=None))

    def test_fixed_mode_with_bytes_ok(self):
        validate_hookspec(_minimal(length_mode="fixed", fixed_bytes=32))

    @pytest.mark.parametrize("fixed_bytes", [-1, 0, 65537])
    def test_fixed_bytes_are_bounded(self, fixed_bytes):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(length_mode="fixed", fixed_bytes=fixed_bytes))

    def test_unknown_length_mode_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(length_mode="until_magic"))


class TestCallSites:
    def test_allow_policy_requires_module_rva_shape(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(call_site_policy="allow",
                                       call_sites=("0xdeadbeef",)))

    def test_allow_policy_valid_call_site(self):
        validate_hookspec(_minimal(call_site_policy="allow",
                                   call_sites=("textrender.dll+0x1a4c0",)))

    def test_call_site_too_long_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(call_site_policy="allow",
                                       call_sites=("m.dll+0x" + "a" * 60,)))

    def test_unknown_call_site_policy_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(call_site_policy="prefer"))


class TestFilterAndAssembly:
    def test_min_chars_range(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(min_chars=-1))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(min_chars=1001))

    def test_assembly_idle_ms_range(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(idle_ms=0)))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(idle_ms=10001)))

    def test_assembly_separator_length_capped(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(separator="x" * 9)))

    def test_assembly_separator_uses_javascript_utf16_length(self):
        validate_hookspec(_minimal(assembly=Assembly(separator="😀" * 4)))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(separator="😀" * 5)))

    def test_assembly_max_chars_range(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(max_chars=0)))
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(max_chars=100001)))

    def test_unknown_assembly_mode_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(assembly=Assembly(mode="batch")))


class TestHookId:
    def test_empty_hook_id_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(hook_id=""))

    def test_hook_id_too_long_rejected(self):
        with pytest.raises(HookSpecError):
            validate_hookspec(_minimal(hook_id="a" * 65))
