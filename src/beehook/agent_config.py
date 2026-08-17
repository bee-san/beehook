"""Compile a host-validated :class:`HookSpec` into the agent's data descriptor.

This is the seam between the Python host and the QuickJS agent (plan Part 4/5).
The host prepends *exactly one* line before ``agent/agent.js`` loads::

    globalThis.__BEEHOOK__ = {…};

and everything the agent needs to resolve, hook, and read arrives in that
object. The agent does a property lookup, never offset math into a ``pushad``
frame Frida does not build, so the AGTH negative-offset -> register-name
convention (D8) is resolved *here*, on the host, where it is unit-testable
without a game (plan Part 10.2). The agent never decodes text, so the encoding
travels as a label only (D4).

Field names are deliberately compact and JSON/ASCII-safe: the config is emitted
with ``ensure_ascii=True`` on one line so a QuickJS stack trace's line numbers
stay host-line + 1.
"""

from __future__ import annotations

from .hcode import HCodeError, register_for_offset
from .hookspec import HookSpec, canonical_encoding, validate_hookspec

__all__ = [
    "AgentConfigError",
    "compile_agent_config",
    "compile_hook_descriptor",
]

# The host validator's per-message ceiling (plan Part 5 "Message validation").
_MAX_TEXT_BYTES_CEILING = 65536

# DBCS lead-byte ranges the agent uses to pair a single-char legacy-codepage
# hook without carrying a codec (plan Part 4 "the agent gets ranges, not a
# codec"). Keyed by the closed encoding-label set the profile may declare.
_LEAD_RANGES: dict[str, list[list[int]]] = {
    "cp932": [[0x81, 0x9F], [0xE0, 0xFC]],
    "shift_jis": [[0x81, 0x9F], [0xE0, 0xFC]],
    "cp936": [[0x81, 0xFE]],
    "cp949": [[0x81, 0xFE]],
    "cp950": [[0x81, 0xFE]],
}

# Encodings whose code unit is two bytes. Everything else is a byte stream.
_TWO_BYTE_ENCODINGS = frozenset({"utf-16", "utf-16-le", "utf-16-be"})


class AgentConfigError(ValueError):
    """A HookSpec could not be compiled into an agent descriptor."""


def _code_unit(encoding: str) -> int:
    """Return the byte width of one code unit for a declared encoding label."""
    return 2 if encoding in _TWO_BYTE_ENCODINGS else 1


def compile_hook_descriptor(spec: HookSpec, *, arch: str) -> dict:
    """Flatten one validated :class:`HookSpec` into the agent's descriptor dict.

    ``arch`` selects the register table for the negative-offset convention. The
    spec is re-validated defensively — the agent is a trust boundary and a
    malformed descriptor must be refused on the host, never shipped (D16).
    """
    try:
        validate_hookspec(spec)
    except Exception as exc:  # HookSpecError is a ValueError subclass
        raise AgentConfigError(f"{spec.hook_id}: invalid hook spec: {exc}") from exc

    encoding = canonical_encoding(spec.encoding)
    unit = _code_unit(encoding)
    descriptor: dict = {
        "id": spec.hook_id,
        "enabled": True,
        "module": spec.module,
        "encoding": encoding,
        "unit": unit,
        "deref": [int(d) for d in spec.deref],
        "padding": int(spec.padding),
        "maxBytes": int(spec.max_bytes),
        "noContext": bool(spec.no_context),
    }

    # --- pointer source: named register vs. entry stack slot ---
    try:
        register = register_for_offset(spec.data_offset, arch)
    except HCodeError as exc:
        raise AgentConfigError(f"{spec.hook_id}: {exc}") from exc
    if register is not None:
        descriptor["from"] = "reg"
        descriptor["reg"] = register
    else:
        descriptor["from"] = "stack"
        descriptor["offset"] = int(spec.data_offset)

    # --- length resolution (four paths; see plan Part 4 callback) ---
    if spec.length_mode == "fixed":
        # validate_hookspec guarantees fixed_bytes is a non-None int here.
        assert spec.fixed_bytes is not None
        descriptor["lenMode"] = "fixed"
        descriptor["fixedBytes"] = int(spec.fixed_bytes)
    elif spec.length_mode == "arg":
        # validate_hookspec guarantees length_arg_offset is a non-None int here.
        assert spec.length_arg_offset is not None
        descriptor["lenMode"] = "arg"
        descriptor["lenOffset"] = int(spec.length_arg_offset)
    elif spec.length_mode == "single_char":
        descriptor["lenMode"] = "char"
    else:  # "strlen" -> forward scan for a terminator
        descriptor["lenMode"] = "scan"
        descriptor["nulRun"] = int(spec.null_terminators)

    lead = _LEAD_RANGES.get(encoding, [])
    if lead and unit == 1:
        descriptor["leadRanges"] = [list(pair) for pair in lead]

    # --- resolution tier ---
    if spec.resolve == "signature":
        descriptor["via"] = "signature"
        descriptor["pattern"] = spec.pattern
        if spec.entry_delta:
            descriptor["entryDelta"] = int(spec.entry_delta)
    elif spec.resolve == "export":
        descriptor["via"] = "export"
        descriptor["export"] = spec.export
        if spec.export_offset:
            descriptor["exportOffset"] = int(spec.export_offset)
    elif spec.resolve == "rva":
        # validate_hookspec guarantees rva is a non-None int for rva resolve.
        assert spec.rva is not None
        descriptor["via"] = "rva"
        # Hex string so QuickJS ptr() arithmetic stays exact past 2**53.
        descriptor["rva"] = f"0x{int(spec.rva):x}"
    else:  # pragma: no cover - Literal guards this
        raise AgentConfigError(f"{spec.hook_id}: unknown resolve mode {spec.resolve!r}")

    return descriptor


def compile_agent_config(
    specs: list[HookSpec],
    *,
    arch: str,
    module: str,
    max_text_bytes: int,
) -> dict:
    """Compile the whole ``__BEEHOOK__`` config object for a session.

    Refuses an empty hook list, duplicate hook ids, and an out-of-range byte
    ceiling — all conditions the host must catch before load, because the agent
    trusts this object completely (it is source, not a message).
    """
    if not specs:
        raise AgentConfigError("at least one hook is required to build an agent config")
    if not module:
        raise AgentConfigError("module is required")
    if (
        isinstance(max_text_bytes, bool)
        or not isinstance(max_text_bytes, int)
        or not (1 <= max_text_bytes <= _MAX_TEXT_BYTES_CEILING)
    ):
        raise AgentConfigError(
            f"max_text_bytes must be an integer in 1..{_MAX_TEXT_BYTES_CEILING}"
        )

    seen: set[str] = set()
    hooks: list[dict] = []
    for spec in specs:
        if spec.hook_id in seen:
            raise AgentConfigError(f"duplicate hook id {spec.hook_id!r}")
        seen.add(spec.hook_id)
        hooks.append(compile_hook_descriptor(spec, arch=arch))

    return {
        "v": 1,
        "module": module,
        "maxTextBytes": int(max_text_bytes),
        "hooks": hooks,
    }
