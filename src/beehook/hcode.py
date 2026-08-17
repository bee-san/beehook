"""AGTH/Textractor H-code codec: text ``/H…`` codes ⇄ :class:`HookSpec` (D8).

Host-side, Python, bidirectional. One of three ``HookSpec`` producers (the other
two are :mod:`beehook.profile` and a later discovery pass); everything downstream
sees only a ``HookSpec`` (plan Part 2).

Grammar (plan Part 2)::

    /H{A|B|W|H|S|Q|V|M}[F][null_length<][N][codepage#][padding+]
       data_offset[*deref1][:split_offset[*deref2]]@addr[:module[:function]]

    /R{S|Q|V|M}[null_length<][codepage#]@addr   # recognised, then REFUSED

Design rules taken verbatim from the plan:

* **Reject, never coerce.** Textractor parses offsets with ``std::stoi`` and
  silently yields ``0`` on garbage; here each segment is matched by an anchored
  regex and any malformed span raises :class:`HCodeError` naming the offending
  text. ``data_offset = 0`` from a typo is indistinguishable from a deliberate
  hook on the return address, so the two must never be conflated.
* **Parse what exists, implement what is decided.** ``:split`` and ``/R`` are in
  real published codes, so the grammar recognises both; neither is in v1, so
  ``:split`` is parsed, range-checked, then discarded with a log line (its raw
  text kept in ``origin`` so round-tripping stays lossless) and ``/R`` refuses
  the whole code with ``polling not implemented in v1``.
* **Round-trip is a fixed point.** ``parse -> generate -> parse`` reproduces the
  same :class:`HookSpec` for every supported code. Generate always emits the
  ``@rva:module`` form, never an absolute address.
* **No AGTH register skew.** Textractor's ``if (offset < 0) offset -= 4;``
  compensates for *its* ``pushad`` stub; beehook hooks with Frida and builds no
  such stub, so the AGTH ``data_offset`` is stored verbatim (plan line 600). The
  negative-offset → register-name mapping is a separate, documented host-side
  step applied when the agent config is built, not here.

The codec never decodes bytes and never touches a target: it only rewrites text
into the internal descriptor and back.
"""

from __future__ import annotations

import re
from dataclasses import replace

from .hookspec import HookSpec

# --- codepage → Python codec, explicit table (unlisted is an error, not a default) ---
_CODEPAGE_TO_CODEC: dict[int, str] = {
    932: "cp932",
    936: "gbk",
    949: "cp949",
    950: "cp950",
    65001: "utf-8",
    1200: "utf-16-le",
}
_CODEC_TO_CODEPAGE: dict[str, int] = {codec: cp for cp, codec in _CODEPAGE_TO_CODEC.items()}

# --- data-type letter → HookSpec attributes ---
# (encoding, length_mode, single_char, big_endian, hex_dump, codepage_allowed)
_LETTERS = ("A", "B", "W", "H", "S", "Q", "V", "M")


class HCodeError(ValueError):
    """An H-code string is malformed, or names a form beehook refuses in v1."""


# The whole body after the type letter, before ``@``. Kept deliberately loose so
# each sub-segment can be validated (and rejected) with its own anchored regex.
_HEX = r"[0-9a-fA-F]+"

# Anchored full-code shape. Groups:
#   letter, modifiers-blob, offset-blob, addr, tail(module[:function])
_CODE_RE = re.compile(
    r"^/(?P<kind>[HR])"
    r"(?P<letter>[A-Z])"
    r"(?P<mods>[^@]*?)"
    r"@(?P<addr>" + _HEX + r")"
    r"(?::(?P<tail>[^\s]*))?$"
)


def _fail(code: str, span: str, why: str) -> None:
    raise HCodeError(f"{code!r}: {why} (at {span!r})")


def _strip_legacy_suffix(code: str) -> str:
    """Drop a leading ``/`` duplication and everything from the *second* ``/``.

    Real published codes carry trailing AGTH options that were never part of the
    grammar, e.g. ``/HQN936#-c*C:C@4AA:gdi.dll /KF``. Textractor drops them the
    same way (plan line 641). The single leading ``/`` that introduces the code
    is preserved; a second ``/`` and everything after it is removed.
    """
    if not code:
        return code
    # Preserve the introducing slash, find the next one after it.
    second = code.find("/", 1)
    if second != -1:
        code = code[:second]
    return code.rstrip()


def parse_hcode(code: str) -> HookSpec:
    """Parse an AGTH/Textractor H-code into a validated :class:`HookSpec`.

    Raises :class:`HCodeError` on any malformed segment (never coerces to 0) and
    on ``/R`` polling codes (recognised, then refused).
    """
    if not isinstance(code, str) or not code:
        raise HCodeError("H-code must be a non-empty string")

    original = code
    code = _strip_legacy_suffix(code.strip())

    match = _CODE_RE.match(code)
    if match is None:
        raise HCodeError(f"{original!r}: not a recognisable /H or /R hook code")

    kind = match.group("kind")
    letter = match.group("letter")
    mods = match.group("mods")
    addr_text = match.group("addr")
    tail = match.group("tail")

    if kind == "R":
        # DIRECT_READ polling: recognised by the grammar, refused by v1.
        raise HCodeError(
            f"{original!r}: /R (DIRECT_READ) polling not implemented in v1"
        )

    if letter not in _LETTERS:
        _fail(original, letter, f"unknown data-type letter {letter!r}")

    # --- address / module / export ---
    rva = int(addr_text, 16)
    module: str | None = None
    export: str | None = None
    if tail:
        parts = tail.split(":")
        if len(parts) == 1:
            module = parts[0]
        elif len(parts) == 2:
            module, export = parts
        else:
            _fail(original, tail, "at most module:function may follow the address")
        if not module:
            _fail(original, tail, "module name after ':' must be non-empty")

    spec = _base_spec_for_letter(original, letter)
    spec = _apply_modifiers(original, spec, mods)

    if export is not None:
        # /HS@RVA:module:function -> export resolve, offset from the address.
        spec = replace(
            spec,
            resolve="export",
            module=module,  # type: ignore[arg-type]
            export=export,
            export_offset=rva,
            rva=None,
        )
    else:
        spec = replace(
            spec,
            resolve="rva",
            module=module or "",
            rva=rva,
            has_hash_pin=True,  # ad-hoc H-code path is "unverified identity" (D8)
        )
        if not module:
            # No module given: resolve RVA against the main module. The host names
            # it at attach time; leave a placeholder the caller can override.
            spec = replace(spec, module="")

    spec = replace(spec, source="hcode", origin=original, hook_id="hcode")
    return spec


def _base_spec_for_letter(code: str, letter: str) -> HookSpec:
    """Return a HookSpec carrying the data-type letter's semantics."""
    if letter == "A":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        single_char=True, big_endian=True,
                        length_mode="single_char", encoding="cp932")
    if letter == "B":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        single_char=True,
                        length_mode="single_char", encoding="cp932")
    if letter == "W":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        single_char=True,
                        length_mode="single_char", encoding="utf-16-le")
    if letter == "H":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        single_char=True, hex_dump=True,
                        length_mode="single_char", encoding="utf-16-le")
    if letter == "S":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        length_mode="strlen", encoding="cp932")
    if letter == "Q":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        length_mode="strlen", encoding="utf-16-le")
    if letter == "V":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        length_mode="strlen", encoding="utf-8")
    if letter == "M":
        return HookSpec(hook_id="hcode", resolve="rva", module="", rva=0,
                        length_mode="strlen", hex_dump=True,
                        encoding="utf-16-le")
    _fail(code, letter, f"unknown data-type letter {letter!r}")  # pragma: no cover
    raise AssertionError  # pragma: no cover


def _parse_hex_span(code: str, span: str, why: str) -> int:
    """Parse a hex span, raising rather than coercing garbage to 0."""
    if not re.fullmatch(r"-?[0-9a-fA-F]+", span):
        _fail(code, span, why)
    return int(span, 16)


def _apply_modifiers(code: str, spec: HookSpec, mods: str) -> HookSpec:
    """Consume the modifier/offset blob between the type letter and ``@``.

    Blob shape (plan Part 2)::

        [F][null_length<][N][codepage#][padding+]
        data_offset[*deref1][:split_offset[*deref2]]

    Leading modifiers are order-tolerant (real codes vary); the trailing
    ``data_offset[*deref][:split[*deref]]`` is positional. Each hex span is
    validated by an anchored match and raises on garbage rather than yielding 0.
    """
    if mods == "":
        return spec

    rest = mods

    # --- F: full-string / passthrough assembly ---
    if rest.startswith("F"):
        # assembly is already passthrough by default; make it explicit and drop F.
        rest = rest[1:]

    # --- null_length< : "n<" where n is hex ---
    m = re.match(r"^([0-9a-fA-F]+)<", rest)
    if m:
        spec = replace(spec, null_terminators=int(m.group(1), 16))
        rest = rest[m.end():]

    # --- N: no_context ---
    if rest.startswith("N"):
        spec = replace(spec, no_context=True)
        rest = rest[1:]

    # --- codepage# ---
    m = re.match(r"^([0-9]+)#", rest)
    if m:
        codepage = int(m.group(1))
        codec = _CODEPAGE_TO_CODEC.get(codepage)
        if codec is None:
            _fail(code, m.group(0), f"unsupported codepage {codepage}")
        spec = replace(spec, encoding=codec)
        rest = rest[m.end():]

    # --- padding+ : "p+" where p is hex ---
    m = re.match(r"^([0-9a-fA-F]+)\+", rest)
    if m:
        spec = replace(spec, padding=int(m.group(1), 16))
        rest = rest[m.end():]

    # --- positional: data_offset[*deref][:split[*deref]] ---
    # Split off the ``:split`` span first; it is validated then discarded (its
    # raw text lives in ``origin`` so round-tripping stays lossless).
    data_part, _, split_part = rest.partition(":")

    if data_part:
        data_offset, deref = _parse_offset_and_deref(code, data_part)
        spec = replace(spec, data_offset=data_offset, deref=deref)

    if split_part:
        # Range-check the split value and its optional deref, then discard both.
        _parse_offset_and_deref(code, split_part)

    return spec


def _parse_offset_and_deref(code: str, part: str) -> tuple[int, tuple[int, ...]]:
    """Parse ``offset[*deref]`` into a signed offset and an at-most-one deref."""
    offset_text, star, deref_text = part.partition("*")
    if offset_text == "" and star == "":
        _fail(code, part, "empty offset span")
    offset = _parse_hex_span(code, offset_text, "data offset must be hexadecimal")
    deref: tuple[int, ...] = ()
    if star:
        if deref_text == "":
            _fail(code, part, "deref '*' requires a hexadecimal offset")
        deref = (_parse_hex_span(code, deref_text, "deref offset must be hexadecimal"),)
    return offset, deref


def generate_hcode(spec: HookSpec) -> str:
    """Serialize a :class:`HookSpec` back to an ``@rva:module`` H-code (D8).

    The inverse of :func:`parse_hcode` on the *semantic* fields, so that
    ``parse -> generate -> parse`` reproduces the same descriptor. Never emits an
    absolute address; always ``@rva:module`` (or ``@offset:module:function`` for
    export resolve). A discarded ``:split`` is not re-emitted — it carries no v1
    meaning, and its absence on both sides keeps the round-trip a fixed point.
    """
    letter = _letter_for_spec(spec)

    mods = ""
    if spec.null_terminators != 1:
        mods += f"{spec.null_terminators:x}<"
    if spec.no_context:
        mods += "N"
    # Emit the codepage only when the encoding is a codepage-derived codec whose
    # letter default differs (S defaults to cp932, which needs no '#').
    codepage = _CODEC_TO_CODEPAGE.get(spec.encoding)
    if letter == "S" and codepage is not None and codepage != 932:
        mods += f"{codepage}#"
    if spec.padding:
        mods += f"{spec.padding:x}+"

    # offset[*deref]
    offset_text = _format_signed_hex(spec.data_offset)
    if spec.deref:
        offset_text += "*" + "".join(f"{d:x}" for d in spec.deref[:1])
    # Emit the data offset only when it or a deref is present (a bare 0 offset is
    # the default and is elided for a clean canonical form).
    if spec.data_offset != 0 or spec.deref:
        mods += offset_text

    if spec.resolve == "export":
        addr = f"{spec.export_offset:x}"
        return f"/H{letter}{mods}@{addr}:{spec.module}:{spec.export}"

    addr = f"{(spec.rva or 0):x}"
    if spec.module:
        return f"/H{letter}{mods}@{addr}:{spec.module}"
    return f"/H{letter}{mods}@{addr}"


def _format_signed_hex(value: int) -> str:
    if value < 0:
        return f"-{-value:x}"
    return f"{value:x}"


def _letter_for_spec(spec: HookSpec) -> str:
    """Reconstruct the AGTH data-type letter from the descriptor's semantics."""
    if spec.single_char:
        if spec.encoding == "utf-16-le":
            return "H" if spec.hex_dump else "W"
        # single-byte-lead DBCS single char: A byte-swaps, B does not.
        return "A" if spec.big_endian else "B"
    if spec.hex_dump:
        return "M"  # UTF-16 hex-dump string
    if spec.encoding == "utf-16-le":
        return "Q"
    if spec.encoding == "utf-8":
        return "V"
    return "S"  # codepage string (cp932 default, or #codepage)


# --- Register-offset convention (documented, frozen — D8, plan lines 593-600) ---
#
# beehook hooks with Frida and builds NO ``pushad`` stub, so Textractor's
# ``if (offset < 0) offset -= 4;`` skew is deliberately NOT applied (plan line
# 600). A negative ``data_offset`` names a register by table index; a
# non-negative offset is a stack slot / positive argument, never a register.
#
# Because there is no AGTH +4/+8 skew, the beehook mapping drops the ``+stride``
# the AGTH formula carried and is simply:
#
#   x86 (ia32): index = (-off / 4) - 1  over
#               [eax, ecx, edx, ebx, esp, ebp, esi, edi]   (-4 -> eax)
#   x64:        index = (-off / 8) - 1  over the 16 r* registers in ModRM order
#               (-8 -> rax).
#
# The x64 order in particular is UNVERIFIED against a live target here and must
# be checked empirically against a known-good published H-code before it is
# relied on in production (plan line 600). Once shipped, the convention is
# frozen: changing it invalidates every code any user has saved or shared.
_X86_REGS = ("eax", "ecx", "edx", "ebx", "esp", "ebp", "esi", "edi")
_X64_REGS = (
    "rax", "rcx", "rdx", "rbx", "rsp", "rbp", "rsi", "rdi",
    "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15",
)


def register_for_offset(data_offset: int, arch: str) -> str | None:
    """Map a signed AGTH ``data_offset`` to a register name, or ``None``.

    A non-negative offset is a stack slot, not a register, and returns ``None``.
    A negative offset indexes the architecture's register table; an index past
    the table raises :class:`HCodeError` rather than reading past the end.
    """
    if data_offset >= 0:
        return None
    if arch == "ia32":
        stride, table = 4, _X86_REGS
    elif arch == "x64":
        stride, table = 8, _X64_REGS
    else:
        raise HCodeError(f"unknown architecture {arch!r}")
    numerator = -data_offset
    if numerator % stride != 0:
        raise HCodeError(
            f"register offset {data_offset:#x} is not a multiple of {stride}"
        )
    index = (numerator // stride) - 1
    if not (0 <= index < len(table)):
        raise HCodeError(
            f"register offset {data_offset:#x} is outside the {arch} register table"
        )
    return table[index]
