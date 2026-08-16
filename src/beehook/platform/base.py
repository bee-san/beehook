"""Narrow platform interfaces, and the Linux-runnable pieces of them.

The acquisition path (reader, later Frida) is Windows-only, but the platform-neutral
core must be importable and testable on Linux. These ``Protocol`` types are the seam:
platform-neutral code depends only on the protocol, the Windows implementation
(``beehook.platform.windows``, Card 2/M6) satisfies it, and tests inject doubles from
``tests/fakes`` that satisfy the same protocol.

Kept deliberately narrow — each protocol is the single job Part 1's component table
assigns it — so a test double is a handful of methods rather than a mock of a whole
OS surface:

* ``ProcessMemory``     — read the target's address space (D16: validate before read).
* ``ExecutableIdentity``— resolve exe path/arch and hash the file (M1's identity input).
* ``WindowMetrics``     — the live client rect that the coordinate scale is derived from
                          (D13: the logical canvas is derived per event, never stored).

``Clock`` lives in ``beehook.clock`` (it is neutral and already has a real + fake
implementation); it is re-exported here so callers have one import for "the interfaces
platform-specific code must provide".
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from ..clock import Clock  # re-exported: the fourth narrow interface (D10/timers)

Arch = Literal["ia32", "x64"]

__all__ = [
    "Arch",
    "Clock",
    "ModuleInfo",
    "TargetInfo",
    "ClientRect",
    "ProcessMemory",
    "ExecutableIdentity",
    "WindowMetrics",
    "PlatformError",
]


class PlatformError(RuntimeError):
    """A platform operation failed (process gone, denied, module absent, short read)."""


@dataclass(frozen=True, slots=True)
class ModuleInfo:
    """A loaded module's live placement, resolved from OUTSIDE the process (M6).

    ``base`` is an absolute address and stays inside the platform layer; everything
    downstream works in module-relative RVAs (invariant 9, see ``beehook.bounds``).
    """

    name: str
    base: int
    size: int
    arch: Arch


@dataclass(frozen=True, slots=True)
class TargetInfo:
    """Identity of a selected target: what the hash gate (M3) selects a profile by."""

    pid: int
    executable_path: str
    executable_name: str
    arch: Arch
    sha256: str


@dataclass(frozen=True, slots=True)
class ClientRect:
    """A window's client area in device pixels — the live input to the scale (D13)."""

    width: int
    height: int


@runtime_checkable
class ProcessMemory(Protocol):
    """Read a target process's memory, having confirmed the range first (D16).

    The Windows implementation wraps ``OpenProcess`` + ``VirtualQueryEx`` +
    ``ReadProcessMemory``; a test double serves scripted bytes. ``is_readable`` is the
    outside-the-process analogue of the agent's ``Process.findRangeByAddress`` and MUST
    be consulted before ``read`` so a stale RVA is a diagnostic, not a partial read.
    """

    def module(self, name: str) -> ModuleInfo:
        """Return the named module's live base/size/arch, or raise ``PlatformError``."""
        ...

    def is_readable(self, address: int, size: int) -> bool:
        """True iff ``[address, address+size)`` is committed and readable right now."""
        ...

    def read(self, address: int, size: int) -> bytes:
        """Read exactly ``size`` bytes or raise ``PlatformError`` (never a short read)."""
        ...


@runtime_checkable
class ExecutableIdentity(Protocol):
    """Resolve and hash a target executable — fail-closed identity (D6, M1)."""

    def resolve(self, *, pid: int | None = None, name: str | None = None) -> TargetInfo:
        """Resolve a target by pid or name to path/arch/sha256, or raise.

        A name matching more than one live process is a refusal (M1 bite), not a pick.
        The SHA-256 is of the on-disk bytes, never the mapped image (M1 bite).
        """
        ...


@runtime_checkable
class WindowMetrics(Protocol):
    """The target window's current client rect (D13: scale derived live, never stored)."""

    def client_rect(self, *, pid: int) -> ClientRect:
        """Return the current client area, or raise ``PlatformError`` if unavailable."""
        ...
