"""Trust-boundary helpers: clamps, bounds checks, and the module-relative rule.

Everything that came out of the target's address space is untrusted (D16): counts,
byte lengths, glyph counts, coordinates, scales, string sizes. These helpers are the
single place those values are pinned to explicit bounds before use, so the check is a
named function with a reason rather than an inline expression scattered across the
decode/geometry/reader paths.

Two families:

* ``clamp_*`` — coerce a target-supplied number into a validated range, refusing
  (``BoundsError``) rather than silently truncating when the input is not even the
  right kind of value (non-int, non-finite, negative count).
* ``require_module_rva`` / ``format_module_rva`` — enforce invariant 9: anything that
  is persisted or that identifies a stream is rendered ``module+0xRVA`` and never a
  bare absolute address. An absolute address is dead after the next launch (ASLR) and
  is not portable between machines, so it is refused here rather than downstream.
"""

from __future__ import annotations

import math
import re

# module+0xRVA, e.g. "Game.exe+0x4970d" or "textrender.dll+0x1A4C0". The module part
# may not contain whitespace or a '+' (that separates it from the RVA).
_MODULE_RVA_RE = re.compile(
    r"^(?P<module>[^\s+/\\:]{1,})\+0x(?P<rva>[0-9a-fA-F]{1,})$"
)

# A bare hex or decimal address with no module — exactly what invariant 9 forbids.
_BARE_ADDRESS_RE = re.compile(r"^(?:0x)?[0-9a-fA-F]+$")


class BoundsError(ValueError):
    """A target-supplied value violated an explicit bound at the trust boundary."""


def clamp_int(value: object, lo: int, hi: int, *, name: str = "value") -> int:
    """Return ``value`` as an int, refusing if it is not an int or is out of range.

    ``bool`` is rejected explicitly — ``True`` is an ``int`` subclass and a boolean
    reaching an integer bound is a type confusion, not a value in ``0..1``.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise BoundsError(f"{name} must be an int, got {type(value).__name__}")
    if not (lo <= value <= hi):
        raise BoundsError(f"{name} must be in {lo}..{hi}, got {value}")
    return value


def clamp_count(value: object, hi: int, *, name: str = "count") -> int:
    """Validate a non-negative count against a hard capacity ceiling.

    A count came out of another process's memory and drives an array read; a negative
    or oversized one is refused so it can never size a buffer or a loop (M3/M6 bite:
    a count above the capacity clamp is a refusal, not a short array).
    """
    return clamp_int(value, 0, hi, name=name)


def clamp_length(value: object, hi: int, *, name: str = "length") -> int:
    """Validate a byte/char length in ``1..hi`` (a zero-length read is a dropped line)."""
    return clamp_int(value, 1, hi, name=name)


def clamp_scale(value: object, hi: float = 16.0, *, name: str = "scale") -> float:
    """Validate a live-derived coordinate scale: finite and ``0 < s <= hi`` (D13).

    The logical canvas is derived from this scale per event; a non-finite or
    non-positive scale would make the derived width/height meaningless, so it is
    refused rather than clamped to an edge.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise BoundsError(f"{name} must be a number, got {type(value).__name__}")
    f = float(value)
    if not math.isfinite(f):
        raise BoundsError(f"{name} must be finite, got {f}")
    if not (0.0 < f <= hi):
        raise BoundsError(f"{name} must be in (0, {hi}], got {f}")
    return f


def clamp_buffer(data: object, max_bytes: int, *, name: str = "buffer") -> bytes:
    """Validate a target-supplied byte buffer against ``max_bytes`` (D16).

    Refuses a non-bytes payload and an over-length one rather than truncating: a
    truncated read decodes into a plausible short line, which is worse than an
    obvious error (both source docs).
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise BoundsError(f"{name} must be bytes-like, got {type(data).__name__}")
    b = bytes(data)
    if len(b) > max_bytes:
        raise BoundsError(f"{name} length {len(b)} exceeds max_bytes {max_bytes}")
    return b


def is_module_rva(text: str) -> bool:
    """True iff ``text`` is a well-formed ``module+0xRVA`` string."""
    return bool(_MODULE_RVA_RE.match(text))


def require_module_rva(text: str, *, name: str = "call_site") -> str:
    """Return ``text`` unchanged iff it is ``module+0xRVA``, else refuse (invariant 9).

    A bare absolute address is refused with a message that names it as such, because
    an absolute address that slips through here is a stream identity / log line that
    does not survive a restart.
    """
    if not isinstance(text, str):
        raise BoundsError(f"{name} must be a str, got {type(text).__name__}")
    if len(text) > 64:
        raise BoundsError(f"{name} {text!r} exceeds 64 chars")
    if _MODULE_RVA_RE.match(text):
        return text
    if _BARE_ADDRESS_RE.match(text):
        raise BoundsError(
            f"{name} {text!r} is a bare absolute address; "
            "use module+0xRVA (invariant 9)"
        )
    raise BoundsError(f"{name} {text!r} must be module+0xRVA")


def format_module_rva(module: str, rva: int) -> str:
    """Render ``(module, rva)`` as the canonical ``module+0xRVA`` form.

    This is the only sanctioned way to produce a call site / persisted address, so a
    module-relative offset is what is stored and nothing ever renders an absolute one.
    """
    if (
        not module
        or "+" in module
        or any(c.isspace() for c in module)
        or any(separator in module for separator in ("/", "\\", ":"))
    ):
        raise BoundsError(
            f"module {module!r} must be a module name with no path separators, '+', or whitespace"
        )
    rva = clamp_int(rva, 0, 0x7FFF_FFFF_FFFF, name="rva")
    return f"{module}+0x{rva:x}"


def to_rva(absolute: int, module_base: int, module_size: int, *, name: str = "address") -> int:
    """Convert an absolute address to a module-relative RVA, refusing out-of-module.

    Invariant 9: nothing that leaks a live address is portable, so an address is only
    accepted once it has been rebased against the module it belongs to; an address
    outside ``[base, base+size)`` is refused rather than rebased to a nonsense RVA.
    """
    absolute = clamp_int(absolute, 0, 0xFFFF_FFFF_FFFF_FFFF, name=name)
    module_base = clamp_int(module_base, 0, 0xFFFF_FFFF_FFFF_FFFF, name="module_base")
    module_size = clamp_int(module_size, 1, 0xFFFF_FFFF, name="module_size")
    if not (module_base <= absolute < module_base + module_size):
        raise BoundsError(
            f"{name} 0x{absolute:x} is outside module "
            f"[0x{module_base:x}, 0x{module_base + module_size:x})"
        )
    return absolute - module_base
