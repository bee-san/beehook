"""Platform seam for beehook.

``beehook.platform.base`` holds the narrow interfaces platform-specific code must
satisfy; ``beehook.platform.windows`` (Card 2/M6) is the Windows implementation and is
imported lazily, never at package import, so this package stays importable on Linux.
"""

from __future__ import annotations

from .base import (
    Arch,
    ClientRect,
    Clock,
    ExecutableIdentity,
    ModuleInfo,
    PlatformError,
    ProcessMemory,
    TargetInfo,
    WindowMetrics,
)

__all__ = [
    "Arch",
    "ClientRect",
    "Clock",
    "ExecutableIdentity",
    "ModuleInfo",
    "PlatformError",
    "ProcessMemory",
    "TargetInfo",
    "WindowMetrics",
]
