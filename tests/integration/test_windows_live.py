"""Opt-in smoke test for the real external Win32 acquisition surface.

Run on Windows only, against a process the operator explicitly selects:

    set BEEHOOK_WINDOWS_PID=1234
    set BEEHOOK_WINDOWS_MODULE=Game.exe
    pytest tests/integration/test_windows_live.py -v

This never injects code and performs no writes. It intentionally does not encode
proprietary profile bytes or claim live MAGES validation.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("win") or not os.environ.get("BEEHOOK_WINDOWS_PID"),
    reason="requires Windows and an explicitly selected BEEHOOK_WINDOWS_PID",
)


def test_selected_process_identity_module_and_window_are_readable() -> None:
    from beehook.platform.windows import (
        WindowsExecutableIdentity,
        WindowsProcessMemory,
        WindowsWindowMetrics,
    )

    pid = int(os.environ["BEEHOOK_WINDOWS_PID"])
    module_name = os.environ.get("BEEHOOK_WINDOWS_MODULE", "Game.exe")
    identity = WindowsExecutableIdentity().resolve(pid=pid)
    assert identity.pid == pid
    assert len(identity.sha256) == 64

    with WindowsProcessMemory(pid=pid) as memory:
        module = memory.module(module_name)
        assert module.size > 0
        assert memory.is_readable(module.base, 1)
        assert len(memory.read(module.base, 1)) == 1

    rect = WindowsWindowMetrics().client_rect(pid=pid)
    assert rect.width > 0
    assert rect.height > 0
