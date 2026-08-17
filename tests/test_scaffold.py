from __future__ import annotations

from dataclasses import FrozenInstanceError
import math

import pytest

from beehook.bounds import (
    BoundsError,
    clamp_buffer,
    clamp_count,
    format_module_rva,
    require_module_rva,
    to_rva,
)
from beehook.cli import main
from beehook.model import CapturedEvent, StreamId
from beehook.platform import ModuleInfo, ProcessMemory


def test_cli_skeleton_is_importable_and_prints_help(capsys):
    assert main([]) == 0
    assert "OCRless text hooker" in capsys.readouterr().out


def test_event_model_is_immutable_and_uses_module_relative_site():
    event = CapturedEvent(
        stream=StreamId("dialogue", "Game.exe+0x1234"),
        payload=b"text",
        encoding="cp932",
        captured_at_ms=10.0,
    )
    with pytest.raises(FrozenInstanceError):
        event.encoding = "utf-8"
    with pytest.raises(ValueError, match=r"module\+0xRVA"):
        StreamId("dialogue", "0x401234")
    with pytest.raises(ValueError, match="finite"):
        CapturedEvent(StreamId("dialogue"), b"text", "cp932", math.inf)


def test_target_values_are_rejected_outside_explicit_bounds():
    assert clamp_count(4, 4) == 4
    assert clamp_buffer(bytearray(b"abc"), 3) == b"abc"
    with pytest.raises(BoundsError):
        clamp_count(True, 4)
    with pytest.raises(BoundsError):
        clamp_buffer(b"abcd", 3)


def test_absolute_address_must_be_inside_module_before_persistence():
    assert to_rva(0x401234, 0x400000, 0x2000) == 0x1234
    assert format_module_rva("Game.exe", 0x1234) == "Game.exe+0x1234"
    assert require_module_rva("Game.exe+0x1234") == "Game.exe+0x1234"
    with pytest.raises(BoundsError, match="outside module"):
        to_rva(0x500000, 0x400000, 0x2000)
    with pytest.raises(BoundsError, match="module"):
        format_module_rva("/tmp/Game.exe", 0x1234)
    with pytest.raises(BoundsError, match=r"module\+0xRVA"):
        require_module_rva("/tmp/Game.exe+0x1234")


class FakeMemory:
    def module(self, name: str) -> ModuleInfo:
        return ModuleInfo(name, 0x400000, 0x1000, "ia32")

    def is_readable(self, address: int, size: int) -> bool:
        return address == 0x400000 and size == 2

    def read(self, address: int, size: int) -> bytes:
        return b"ok"


def test_platform_protocol_accepts_a_linux_test_double():
    memory: ProcessMemory = FakeMemory()
    assert isinstance(memory, ProcessMemory)
    assert memory.module("Game.exe").base == 0x400000
    assert memory.is_readable(0x400000, 2)
    assert memory.read(0x400000, 2) == b"ok"
