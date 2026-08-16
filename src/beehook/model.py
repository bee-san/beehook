"""Immutable host-side data models.

These are passive value objects shared across decode/assemble/diagnostics.
GSM/OwOCR serialization lives in gsm_compat.py (Card 3), never here.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Literal

from .bounds import BoundsError, require_module_rva

DiagLevel = Literal["info", "warn", "error"]


@dataclass(frozen=True, slots=True)
class StreamId:
    """Stream identity is (hook id, call site) and nothing else (D9).

    ``call_site`` is a return address rendered as ``module+0xRVA`` — never a
    bare absolute address (D9/D17). Empty call_site means merged (no_context).
    """

    hook_id: str
    call_site: str = ""

    def __post_init__(self) -> None:
        if not self.hook_id:
            raise ValueError("hook_id must be non-empty")
        if self.call_site:
            try:
                require_module_rva(self.call_site)
            except BoundsError as exc:
                raise ValueError("call_site must be module+0xRVA") from exc

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.hook_id}@{self.call_site}" if self.call_site else self.hook_id


@dataclass(frozen=True, slots=True)
class CapturedEvent:
    """One validated acquisition event before host-side decoding."""

    stream: StreamId
    payload: bytes
    encoding: str
    captured_at_ms: float

    def __post_init__(self) -> None:
        if not isinstance(self.payload, bytes):
            raise TypeError("payload must be bytes")
        if not self.encoding:
            raise ValueError("encoding must be non-empty")
        if not math.isfinite(self.captured_at_ms):
            raise ValueError("captured_at_ms must be finite")
        if self.captured_at_ms < 0:
            raise ValueError("captured_at_ms must be non-negative")


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """A non-fatal condition. Diagnostics never suppress a text line (D12)."""

    level: DiagLevel
    code: str
    message: str
    hook_id: str = ""
    call_site: str = ""


@dataclass(frozen=True, slots=True)
class GlyphMeasurement:
    """One engine glyph's logical-space rectangle, keyed on engine index.

    Coordinates are signed integers in the engine's logical space (D13);
    glyphs may sit at negative logical coordinates mid-layout.
    """

    engine_index: int
    x: int
    y: int
    width: int
    height: int
    text: str = ""


@dataclass(frozen=True, slots=True)
class Decoded:
    """Return type of a profile ``decoder.py`` and of decode.py internally.

    ``glyph_text`` is keyed on ENGINE glyph index (never Python string index)
    and is empty when the profile declares no geometry (plan Part 5).
    """

    text: str
    glyph_text: tuple[GlyphMeasurement, ...] = ()
    warnings: tuple[Diagnostic, ...] = ()


@dataclass(frozen=True, slots=True)
class DecodedLine:
    """A committed line, egress order assigned at commit time."""

    seq: int
    stream: StreamId
    text: str
    encoding: str
    t_first_ms: float
    t_commit_ms: float
    warnings: tuple[Diagnostic, ...] = field(default_factory=tuple)
