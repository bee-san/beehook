"""Reusable synthetic memory/process/window doubles for Linux-runnable reader tests.

The reader (``beehook.reader``) never touches a real process: it drives the
narrow platform protocols (``ProcessMemory`` / ``WindowMetrics`` from
``beehook.platform.base``). These fakes satisfy those protocols with scriptable
memory, so every read-consistency property the reader must have — torn reads,
short reads, unreadable regions, a target that exits mid-poll — is a
deterministic Linux test rather than a live Windows session.

``FakeArrayMemory`` models the MAGES layout directly: a ``uint32`` glyph count,
a ``uint16`` code array, ``int32`` metric records, ``int32`` signed positions,
and two ``float32`` render scales, each at its own module-relative RVA. Tests
mutate it between or *during* a poll pass (via ``on_read`` hooks) to script a
tear, and assert on the reader's snapshot or diagnostics.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Callable

from beehook.platform.base import ClientRect, ModuleInfo, PlatformError

_MODULE_BASE = 0x0040_0000
_U32_MAX = 0xFFFF_FFFF


@dataclass
class FakeArrayMemory:
    """Scriptable module-relative memory for the reader's array reads.

    Regions are keyed by RVA; a read of a range not fully inside a declared
    region is refused as unreadable (the outside-the-process analogue of a stale
    RVA landing in unmapped memory). ``on_read`` is called before each read and
    may mutate the regions to script a mid-pass tear.
    """

    module_name: str = "Game.exe"
    arch: str = "ia32"
    pid: int = 4242
    regions: dict[int, bytearray] = field(default_factory=dict)
    module_size: int = 0x0200_0000
    alive: bool = True
    on_read: Callable[[int, int], None] | None = None
    read_calls: list[tuple[int, int]] = field(default_factory=list)

    # --- authoring helpers ---------------------------------------------------

    def set_bytes(self, rva: int, data: bytes) -> None:
        self.regions[rva] = bytearray(data)

    def set_u32(self, rva: int, value: int) -> None:
        self.regions[rva] = bytearray(struct.pack("<I", value & _U32_MAX))

    def set_u16_array(self, rva: int, values: list[int]) -> None:
        self.regions[rva] = bytearray(struct.pack(f"<{len(values)}H", *values))

    def set_metrics(self, rva: int, records: list[tuple[int, int, int, int]]) -> None:
        """Each record is (ink_width, field1, advance_width, height) as int32."""
        buffer = bytearray()
        for record in records:
            buffer += struct.pack("<4i", *record)
        self.regions[rva] = buffer

    def set_positions(self, rva: int, positions: list[tuple[int, int]]) -> None:
        buffer = bytearray()
        for x, y in positions:
            buffer += struct.pack("<2i", x, y)
        self.regions[rva] = buffer

    def set_f32(self, rva: int, value: float) -> None:
        self.regions[rva] = bytearray(struct.pack("<f", value))

    def set_raw_f32(self, rva: int, raw: bytes) -> None:
        """Place exactly four raw bytes (for scripting NaN/Inf scale patterns)."""
        if len(raw) != 4:
            raise ValueError("f32 raw must be 4 bytes")
        self.regions[rva] = bytearray(raw)

    # --- ProcessMemory protocol (module-relative, invariant 9) ---------------

    def module(self, name: str) -> ModuleInfo:
        if not self.alive:
            raise PlatformError("target process has exited")
        if name.casefold() != self.module_name.casefold():
            raise PlatformError(f"module {name!r} not found in synthetic target")
        return ModuleInfo(self.module_name, _MODULE_BASE, self.module_size, self.arch)  # type: ignore[arg-type]

    def _region_for(self, rva: int, size: int) -> bytearray | None:
        for base, data in self.regions.items():
            if base <= rva and rva + size <= base + len(data):
                return data
        return None

    def is_readable_rva(self, module: str, rva: int, size: int) -> bool:
        if not self.alive or module.casefold() != self.module_name.casefold():
            return False
        if isinstance(rva, bool) or isinstance(size, bool):
            return False
        if not isinstance(rva, int) or not isinstance(size, int) or rva < 0 or size < 0:
            return False
        region = self._region_for(rva, size)
        return region is not None

    def read_rva(self, module: str, rva: int, size: int) -> bytes:
        self.read_calls.append((rva, size))
        if self.on_read is not None:
            self.on_read(rva, size)
        if not self.alive:
            raise PlatformError("target process has exited")
        if module.casefold() != self.module_name.casefold():
            raise PlatformError(f"module {module!r} not found in synthetic target")
        region = self._region_for(rva, size)
        if region is None:
            raise PlatformError(
                f"range rva=0x{rva:x} size={size} is not committed/readable"
            )
        offset = rva - next(base for base in self.regions if base <= rva < base + len(self.regions[base]))
        return bytes(region[offset : offset + size])


@dataclass
class FakeWindowMetrics:
    """A scriptable client rect for the reader's live coordinate space."""

    width: int = 1280
    height: int = 720
    available: bool = True

    def client_rect(self, *, pid: int) -> ClientRect:
        if not self.available:
            raise PlatformError("no visible top-level window for pid")
        if self.width <= 0 or self.height <= 0:
            raise PlatformError("client rect must be positive")
        return ClientRect(self.width, self.height)
