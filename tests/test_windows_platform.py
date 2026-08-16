"""The Windows acquisition layer imports safely on Linux and fails closed.

The acquisition path is Windows-only, but the platform-neutral core must be able
to import ``beehook.platform.windows`` on Linux CI without a Windows API or Frida
present (pyproject keeps that optional). So construction — not import — is where a
non-Windows host is refused, and it is refused with a clear ``PlatformError``.
"""

from __future__ import annotations

import importlib

import pytest

from beehook.platform import ExecutableIdentity, ProcessMemory, WindowMetrics
from beehook.platform.base import PlatformError


def test_windows_module_imports_on_any_platform() -> None:
    module = importlib.import_module("beehook.platform.windows")
    # The concrete classes are present as importable symbols even off-Windows.
    for name in ("WindowsProcessMemory", "WindowsExecutableIdentity", "WindowsWindowMetrics"):
        assert hasattr(module, name)


def test_windows_classes_declare_the_platform_protocols() -> None:
    module = importlib.import_module("beehook.platform.windows")
    # Protocol conformance is structural; assert the methods exist on the class.
    assert hasattr(module.WindowsProcessMemory, "read")
    assert hasattr(module.WindowsProcessMemory, "is_readable")
    assert hasattr(module.WindowsProcessMemory, "module")
    assert hasattr(module.WindowsExecutableIdentity, "resolve")
    assert hasattr(module.WindowsWindowMetrics, "client_rect")


def test_constructing_a_windows_reader_off_windows_is_refused(monkeypatch) -> None:
    module = importlib.import_module("beehook.platform.windows")
    # Force the non-Windows branch regardless of the host actually running.
    monkeypatch.setattr(module.sys, "platform", "linux", raising=False)
    with pytest.raises(PlatformError, match="Windows"):
        module.WindowsProcessMemory(pid=4242)
    with pytest.raises(PlatformError, match="Windows"):
        module.WindowsExecutableIdentity()
    with pytest.raises(PlatformError, match="Windows"):
        module.WindowsWindowMetrics()


def test_windows_reader_uses_minimal_process_rights() -> None:
    module = importlib.import_module("beehook.platform.windows")
    # PROCESS_QUERY_INFORMATION (0x0400) | PROCESS_VM_READ (0x0010) and nothing
    # else — no VM_WRITE, no VM_OPERATION, no ALL_ACCESS (plan M6).
    assert module._PROCESS_QUERY_INFORMATION == 0x0400
    assert module._PROCESS_VM_READ == 0x0010
    assert module._OPEN_RIGHTS == (0x0400 | 0x0010)


def test_process_name_resolution_refuses_ambiguous_identity() -> None:
    module = importlib.import_module("beehook.platform.windows")
    with pytest.raises(PlatformError, match="ambiguous"):
        module._select_unique_process(((10, "Game.exe"), (20, "game.EXE")), "Game.exe")


def test_process_name_resolution_is_case_insensitive_and_exact() -> None:
    module = importlib.import_module("beehook.platform.windows")
    assert module._select_unique_process(
        ((10, "Other.exe"), (20, "GAME.exe")), "game.EXE"
    ) == 20
