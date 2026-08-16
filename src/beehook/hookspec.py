"""The internal hook descriptor and its bounds validator.

One descriptor, three producers: profile.py (TOML), hcode.py (H-codes), and a
later discovery pass. Everything downstream sees only ``HookSpec`` (plan Part 2).

A ``HookSpec`` may originate from a user's guess, so ``validate_hookspec``
bounds-checks every field before the spec is used to install a hook (D16).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

Resolve = Literal["signature", "rva", "export"]
LengthMode = Literal["strlen", "arg", "single_char", "fixed"]
AssemblyMode = Literal["passthrough", "debounce", "accumulate"]
CallSitePolicy = Literal["any", "allow", "block"]

_CALL_SITE_RE = re.compile(r"^[^\s]+\+0x[0-9a-fA-F]+$")


class HookSpecError(ValueError):
    """A HookSpec field violated an explicit bound."""


@dataclass(frozen=True, slots=True)
class Assembly:
    mode: AssemblyMode = "passthrough"
    idle_ms: int = 200
    separator: str = "\n"
    dedupe_consecutive: bool = True
    reverse: bool = False
    max_chars: int = 3000


@dataclass(frozen=True, slots=True)
class HookSpec:
    hook_id: str
    resolve: Resolve
    module: str
    # signature
    pattern: str | None = None
    entry_delta: int = 0
    # rva
    rva: int | None = None
    has_hash_pin: bool = False
    # export
    export: str | None = None
    export_offset: int = 0
    # frame access
    data_offset: int = 0
    deref: tuple[int, ...] = ()
    padding: int = 0
    # length
    length_mode: LengthMode = "strlen"
    length_arg_offset: int | None = None
    fixed_bytes: int | None = None
    null_terminators: int = 1
    max_bytes: int = 4096
    # interpretation (label only; agent never decodes, D4)
    encoding: str = "cp932"
    single_char: bool = False
    big_endian: bool = False
    hex_dump: bool = False
    # stream identity and policy
    no_context: bool = False
    call_site_policy: CallSitePolicy = "any"
    call_sites: tuple[str, ...] = ()
    # host-side behaviour
    filter_mode_arg: int = -1
    filter_accepted: tuple[int, ...] = ()
    min_chars: int = 1
    assembly: Assembly = field(default_factory=Assembly)
    # provenance
    source: Literal["profile", "hcode", "discovery"] = "profile"
    origin: str = ""


def validate_hookspec(spec: HookSpec) -> None:
    """Raise HookSpecError if any field is out of bounds.

    Modelled on plan Part 2's manifest gate: refuse with a specific reason
    rather than silently degrade.
    """
    hid = spec.hook_id
    if not (1 <= len(hid) <= 64):
        raise HookSpecError("hook_id must be 1..64 chars")
    if not spec.module:
        raise HookSpecError(f"{hid}: module is required")
    if any(separator in spec.module for separator in ("/", "\\", ":")):
        raise HookSpecError(f"{hid}: module must be a module name, not a path")

    # --- resolve mode ---
    if spec.resolve == "signature":
        if not spec.pattern:
            raise HookSpecError(f"{hid}: signature resolve requires a pattern")
        if not (-0x400 <= spec.entry_delta <= 0x400):
            raise HookSpecError(f"{hid}: entry_delta must be in -0x400..0x400")
    elif spec.resolve == "export":
        if not spec.export:
            raise HookSpecError(f"{hid}: export resolve requires an export name")
        if spec.entry_delta != 0:
            raise HookSpecError(f"{hid}: entry_delta is only valid for signature resolve")
        if not (-0x400 <= spec.export_offset <= 0x400):
            raise HookSpecError(f"{hid}: export_offset must be in -0x400..0x400")
    elif spec.resolve == "rva":
        if spec.rva is None:
            raise HookSpecError(f"{hid}: rva resolve requires an rva value")
        if not spec.has_hash_pin:
            # A fixed rva on an unpinned build reads arbitrary memory (D6).
            raise HookSpecError(f"{hid}: rva resolve requires a known_sha256 hash pin")
        if isinstance(spec.rva, bool) or not isinstance(spec.rva, int) or not (
            0 <= spec.rva <= 0xFFFF_FFFF_FFFF
        ):
            raise HookSpecError(f"{hid}: rva must be an integer in 0..0xffffffffffff")
        if spec.entry_delta != 0:
            raise HookSpecError(f"{hid}: entry_delta is only valid for signature resolve")
    else:  # pragma: no cover - Literal guards this
        raise HookSpecError(f"{hid}: unknown resolve mode {spec.resolve!r}")

    # --- frame access ---
    if abs(spec.data_offset) > 0x1000:
        raise HookSpecError(f"{hid}: |data_offset| must be <= 0x1000")
    if len(spec.deref) > 4:
        raise HookSpecError(f"{hid}: deref chain length must be <= 4")
    for d in spec.deref:
        if not (0 <= d <= 0x10000):
            raise HookSpecError(f"{hid}: each deref element must be in 0..0x10000")
    if not (0 <= spec.padding <= 4096):
        raise HookSpecError(f"{hid}: padding must be in 0..4096")

    # --- length ---
    if spec.length_mode not in ("strlen", "arg", "single_char", "fixed"):
        raise HookSpecError(f"{hid}: unknown length mode {spec.length_mode!r}")
    if spec.length_mode == "arg":
        if spec.length_arg_offset is None:
            raise HookSpecError(f"{hid}: length_mode 'arg' requires length_arg_offset")
        if isinstance(spec.length_arg_offset, bool) or not isinstance(
            spec.length_arg_offset, int
        ) or abs(spec.length_arg_offset) > 0x1000:
            raise HookSpecError(f"{hid}: |length_arg_offset| must be <= 0x1000")
    if spec.length_mode == "fixed":
        if spec.fixed_bytes is None:
            raise HookSpecError(f"{hid}: length_mode 'fixed' requires fixed_bytes")
        if isinstance(spec.fixed_bytes, bool) or not isinstance(spec.fixed_bytes, int) or not (
            1 <= spec.fixed_bytes <= 65536
        ):
            raise HookSpecError(f"{hid}: fixed_bytes must be in 1..65536")
    if not (1 <= spec.null_terminators <= 4):
        raise HookSpecError(f"{hid}: null_terminators must be in 1..4")
    if not (1 <= spec.max_bytes <= 65536):
        raise HookSpecError(f"{hid}: max_bytes must be in 1..65536")

    # --- stream identity / policy ---
    if spec.call_site_policy not in ("any", "allow", "block"):
        raise HookSpecError(f"{hid}: unknown call-site policy {spec.call_site_policy!r}")
    if spec.call_site_policy in ("allow", "block"):
        for cs in spec.call_sites:
            if len(cs) > 64:
                raise HookSpecError(f"{hid}: call site {cs!r} exceeds 64 chars")
            if not _CALL_SITE_RE.match(cs):
                raise HookSpecError(
                    f"{hid}: call site {cs!r} must be module+0xRVA (no absolute address)"
                )

    # --- filter ---
    if not (0 <= spec.min_chars <= 1000):
        raise HookSpecError(f"{hid}: min_chars must be in 0..1000")

    # --- assembly ---
    a = spec.assembly
    if a.mode not in ("passthrough", "debounce", "accumulate"):
        raise HookSpecError(f"{hid}: unknown assembly mode {a.mode!r}")
    if not (1 <= a.idle_ms <= 10000):
        raise HookSpecError(f"{hid}: assembly.idle_ms must be in 1..10000")
    if len(a.separator) > 8:
        raise HookSpecError(f"{hid}: assembly.separator must be <= 8 chars")
    if not (1 <= a.max_chars <= 100000):
        raise HookSpecError(f"{hid}: assembly.max_chars must be in 1..100000")
