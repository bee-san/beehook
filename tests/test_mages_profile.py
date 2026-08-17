"""The shipped MAGES profile loads and its decoder + tables are usable.

Proves profile identity refusal (hash mismatch / wrong exe) and that the
placeholder charset parses, without needing the proprietary game.
"""

from __future__ import annotations

import struct

import pytest

from beehook.decode import DecodeContext, load_charset_tables, load_profile_decoder
from beehook.profile import ProfileError, load_profile, select_profile
from beehook.reader import create_mages_reader
from beehook.platform.base import TargetInfo
from tests.conftest import PROFILE_ROOT
from tests.fakes.memory import FakeWindowMetrics

PROFILE_ID = "mages-steins-gate-steam"
PINNED_SHA256 = "cbbc5dab18edc344d05c01d4d08819fbc0a68a78741956831752986009b69e16"


def test_shipped_mages_profile_loads_under_current_schema() -> None:
    profile = load_profile(PROFILE_ROOT / PROFILE_ID)
    assert profile.id == PROFILE_ID
    assert profile.arch == "ia32"
    assert profile.executable_names == ("Game.exe",)
    assert PINNED_SHA256 in profile.known_sha256
    # One hash-pinned rva reader descriptor.
    assert len(profile.hooks) == 1
    hook = profile.hooks[0]
    assert hook.resolve == "rva"
    assert hook.has_hash_pin is True
    assert hook.encoding == "decoder:decoder.py"


def test_shipped_profile_is_selected_only_for_the_pinned_identity() -> None:
    selected = select_profile(
        (PROFILE_ROOT,),
        arch="ia32",
        executable_name="Game.exe",
        sha256=PINNED_SHA256,
    )
    assert selected.id == PROFILE_ID


def test_shipped_profile_refuses_a_mismatched_hash() -> None:
    with pytest.raises(ProfileError, match="no profile matches"):
        select_profile(
            (PROFILE_ROOT,),
            arch="ia32",
            executable_name="Game.exe",
            sha256="0" * 64,
        )


def test_shipped_profile_refuses_a_wrong_architecture() -> None:
    with pytest.raises(ProfileError, match="no profile matches"):
        select_profile(
            (PROFILE_ROOT,),
            arch="x64",
            executable_name="Game.exe",
            sha256=PINNED_SHA256,
        )


def test_shipped_placeholder_charset_and_decoder_round_trip() -> None:
    directory = PROFILE_ROOT / PROFILE_ID
    tables = load_charset_tables(directory, overrides=None)
    decoder = load_profile_decoder(directory, "decoder.py")

    # 'H','I' from the placeholder ASCII slots, then the trailing line-end control.
    payload = struct.pack("<3H", 0x0048, 0x0049, 0x8003)
    ctx = DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py")
    assert decoder.decode(payload, tables, ctx).text == "HI"


def test_unverified_profile_names_manual_future_evidence_not_a_stub_command() -> None:
    directory = PROFILE_ROOT / PROFILE_ID
    evidence = (directory / "EVIDENCE.md").read_text(encoding="utf-8")
    manifest = (directory / "profile.toml").read_text(encoding="utf-8")
    combined = evidence + manifest

    assert "beehook profiles test" not in combined
    assert 'status = "unverified"' in manifest
    for required_evidence in (
        "Windows",
        "pinned SHA-256",
        "Count/codes RVAs",
        "Array write order",
        "Decoded dialogue",
        "1280x720 and 1920x1080",
        "[[meta.verified_on]]",
    ):
        assert required_evidence in evidence


class _Identity:
    def __init__(self, sha256: str) -> None:
        self.sha256 = sha256

    def resolve(self, *, pid=None, name=None) -> TargetInfo:
        return TargetInfo(4242, "C:/Game.exe", "Game.exe", "ia32", self.sha256)


def test_reader_factory_revalidates_identity_on_the_attached_process_handle() -> None:
    opened = False
    closed = 0

    class Memory:
        def target_info(self) -> TargetInfo:
            return TargetInfo(4242, "C:/Other.exe", "Other.exe", "ia32", "0" * 64)

        def close(self) -> None:
            nonlocal closed
            closed += 1

    def memory_factory(pid: int):
        nonlocal opened
        opened = True
        return Memory()

    with pytest.raises(ProfileError, match="no profile matches"):
        create_mages_reader(
            profile_roots=(PROFILE_ROOT,),
            pid=4242,
            identity=_Identity(PINNED_SHA256),
            memory_factory=memory_factory,
        )
    assert opened is True
    assert closed == 1


def test_reader_factory_transfers_memory_ownership_and_closes_exactly_once() -> None:
    class Memory:
        def __init__(self) -> None:
            self.close_calls = 0

        def target_info(self) -> TargetInfo:
            return TargetInfo(
                4242,
                "C:/Game.exe",
                "Game.exe",
                "ia32",
                PINNED_SHA256,
            )

        def close(self) -> None:
            self.close_calls += 1

    memory = Memory()
    reader = create_mages_reader(
        profile_roots=(PROFILE_ROOT,),
        pid=4242,
        identity=_Identity(PINNED_SHA256),
        memory_factory=lambda pid: memory,
        window=FakeWindowMetrics(),
    )

    reader.close()
    reader.close()

    assert memory.close_calls == 1
