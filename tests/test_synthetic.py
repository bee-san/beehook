from __future__ import annotations

import hashlib

import pytest

from beehook.platform import ExecutableIdentity, PlatformError, ProcessMemory
from beehook.synthetic import SyntheticTarget


def make_target() -> SyntheticTarget:
    return SyntheticTarget(
        module_name="Game.exe",
        module_bytes=b"0123456789",
        executable_bytes=b"synthetic executable v1",
        pid=4242,
        arch="ia32",
    )


def test_synthetic_target_reads_only_valid_module_relative_ranges():
    target = make_target()

    assert target.is_readable_rva("Game.exe", 2, 4)
    assert target.read_rva("Game.exe", 2, 4) == b"2345"
    assert target.read_rva("Game.exe", 10, 0) == b""

    for rva, size in [(-1, 1), (0, -1), (8, 3), (11, 0), (True, 1)]:
        assert not target.is_readable_rva("Game.exe", rva, size)
        with pytest.raises(PlatformError, match="outside synthetic module"):
            target.read_rva("Game.exe", rva, size)


def test_synthetic_target_satisfies_platform_memory_protocol():
    target = make_target()
    memory: ProcessMemory = target
    module = memory.module("Game.exe")

    assert isinstance(target, ProcessMemory)
    assert memory.is_readable(module.base + 1, 3)
    assert memory.read(module.base + 1, 3) == b"123"


def test_synthetic_target_can_inject_a_sanitized_partial_read():
    target = make_target()
    target.partial_read_at("Game.exe", 2, requested_size=4, returned_size=2)

    with pytest.raises(PlatformError) as raised:
        target.read_rva("Game.exe", 2, 4)

    message = str(raised.value)
    assert message == "partial read at Game.exe+0x2: expected 4 bytes, received 2"
    assert "2345" not in message
    assert "0x1000" not in message


def test_synthetic_identity_is_derived_from_controllable_executable_bytes():
    target = make_target()
    identity: ExecutableIdentity = target

    resolved = identity.resolve(pid=4242)
    assert isinstance(target, ExecutableIdentity)
    assert resolved.sha256 == hashlib.sha256(b"synthetic executable v1").hexdigest()
    assert resolved.executable_path == "synthetic://Game.exe"
    assert identity.resolve(name="game.EXE") == resolved

    with pytest.raises(PlatformError, match="does not match"):
        identity.resolve(pid=1)
    with pytest.raises(PlatformError, match="exactly one"):
        identity.resolve()
    with pytest.raises(PlatformError, match="exactly one"):
        identity.resolve(pid=4242, name="Game.exe")


def test_synthetic_target_change_replaces_memory_and_identity_atomically():
    target = make_target()
    before = target.resolve(pid=4242)

    target.change(
        module_bytes=b"new memory",
        executable_bytes=b"synthetic executable v2",
        pid=4343,
    )

    after = target.resolve(pid=4343)
    assert after.sha256 != before.sha256
    assert target.read_rva("Game.exe", 0, 3) == b"new"
    with pytest.raises(PlatformError, match="does not match"):
        target.resolve(pid=4242)
