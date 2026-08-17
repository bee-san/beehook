"""Strict trust-boundary and rank tests for profile loading."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

import beehook.profile as profile_module
from beehook.profile import (
    ProfileError,
    load_profile,
    profile_search_roots,
    select_profile,
)
from tests.conftest import minimal_toml, write_profile


class TestStrictSchema:
    @pytest.mark.parametrize(
        "extra",
        [
            "mystery = true",
            "[target]\nabsolute_address = 4198400",
            "[[hook]]\nid = \"extra\"\nresolve = { mode = \"signature\", module = \"Game.exe\", pattern = \"90\" }\nabsolute_address = 4198400",
        ],
    )
    def test_unknown_fields_are_rejected(self, profiles_root: Path, extra: str) -> None:
        body = minimal_toml()
        if extra == "mystery = true":
            body = body.replace("[meta]", "mystery = true\n[meta]", 1)
        elif extra.startswith("[target]"):
            body = body.replace("[target]", extra, 1)
        else:
            body += f"\n{extra}\n"
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match="unknown field"):
            load_profile(pdir)

    @pytest.mark.parametrize(
        "replacement, message",
        [
            ('mode = "signature"', "pattern"),
            ('mode = "signature", pattern = "90", rva = "0x10"', "only valid"),
            ('mode = "export", export = "DrawTextA", pattern = "90"', "only valid"),
            ('mode = "rva", rva = 16', "0x-prefixed"),
            ('mode = "rva", rva = "0x1000000000000"', "rva"),
        ],
    )
    def test_resolve_schema_is_mode_strict(
        self,
        profiles_root: Path,
        replacement: str,
        message: str,
    ) -> None:
        pin = ["a" * 64] if 'mode = "rva"' in replacement else None
        body = minimal_toml(known_sha256=pin).replace(
            'mode = "signature", module = "Game.exe", pattern = "55 8b ec"',
            f'{replacement}, module = "Game.exe"',
        )
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match=message):
            load_profile(pdir)

    @pytest.mark.parametrize("path", ["/tmp/decoder.py", "C:/outside/decoder.py", "../decoder.py", "sub/../../decoder.py"])
    def test_resource_escape_forms_are_rejected(
        self, profiles_root: Path, path: str
    ) -> None:
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(encoding=f"decoder:{path}"),
        )

        with pytest.raises(ProfileError, match="inside the profile directory"):
            load_profile(pdir)

    def test_mode_specific_length_fields_are_rejected(
        self, profiles_root: Path
    ) -> None:
        body = minimal_toml().replace(
            "[hook.assembly]",
            'length = { mode = "strlen", offset = 8 }\n[hook.assembly]',
        )
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match="only valid"):
            load_profile(pdir)

    def test_absolute_call_site_is_rejected_even_for_any_policy(
        self, profiles_root: Path
    ) -> None:
        body = minimal_toml().replace(
            "[hook.assembly]",
            '[hook.call_sites]\npolicy = "any"\nlist = ["0x7ff612341000"]\n\n[hook.assembly]',
        )
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match="absolute address"):
            load_profile(pdir)

    def test_profile_directory_must_be_a_real_contained_directory(
        self, profiles_root: Path, tmp_path: Path
    ) -> None:
        real = write_profile(tmp_path, "pc-example-steam", minimal_toml())
        link = profiles_root / "pc-example-steam"
        link.symlink_to(real, target_is_directory=True)

        with pytest.raises(ProfileError, match="symbolic link"):
            load_profile(link)

    def test_profile_directory_rejects_a_symlinked_ancestor(
        self, tmp_path: Path
    ) -> None:
        real_parent = tmp_path / "real-parent"
        real_parent.mkdir()
        profile = write_profile(
            real_parent,
            "pc-example-steam",
            minimal_toml(),
        )
        linked_parent = tmp_path / "linked-parent"
        linked_parent.symlink_to(real_parent, target_is_directory=True)

        with pytest.raises(ProfileError, match="symbolic link|reparse"):
            load_profile(linked_parent / profile.name)

    @pytest.mark.parametrize(
        "resource",
        ["assets/decoder.py", r"assets\decoder.py"],
        ids=["posix-form", "windows-form"],
    )
    def test_resource_rejects_a_symlinked_directory_component(
        self,
        profiles_root: Path,
        resource: str,
    ) -> None:
        toml_resource = resource.replace("\\", "\\\\")
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(encoding=f"decoder:{toml_resource}"),
            extra_files={"assets/decoder.py": "def decode(*args): return None\n"},
        )
        assets = pdir / "assets"
        real_assets = pdir / "real-assets"
        assets.rename(real_assets)
        assets.symlink_to(real_assets, target_is_directory=True)

        with pytest.raises(ProfileError, match="symbolic link|reparse"):
            load_profile(pdir)

    def test_profile_directory_rejects_a_windows_reparse_attribute(
        self,
        monkeypatch: pytest.MonkeyPatch,
        profiles_root: Path,
    ) -> None:
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(),
        )
        real_lstat = Path.lstat

        class ReparseMetadata:
            st_file_attributes = 0x400

            def __init__(self, metadata: Any) -> None:
                self._metadata = metadata

            def __getattr__(self, name: str) -> Any:
                return getattr(self._metadata, name)

        def marked_lstat(path: Path) -> Any:
            metadata = real_lstat(path)
            return ReparseMetadata(metadata) if path == pdir else metadata

        monkeypatch.setattr(Path, "lstat", marked_lstat)

        with pytest.raises(ProfileError, match="reparse"):
            load_profile(pdir)

    def test_manifest_swap_to_symlink_during_open_is_refused(
        self,
        monkeypatch: pytest.MonkeyPatch,
        profiles_root: Path,
        tmp_path: Path,
    ) -> None:
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(),
        )
        manifest = pdir / "profile.toml"
        outside = tmp_path / "outside.toml"
        outside.write_text(minimal_toml(), encoding="utf-8")
        real_open = os.open
        raced = False

        def racing_open(
            path: str | bytes,
            flags: int,
            mode: int = 0o777,
            *,
            dir_fd: int | None = None,
        ) -> int:
            nonlocal raced
            if not raced and Path(os.fsdecode(path)).name == "profile.toml":
                raced = True
                manifest.unlink()
                manifest.symlink_to(outside)
            return real_open(path, flags, mode, dir_fd=dir_fd)

        monkeypatch.setattr(profile_module.os, "open", racing_open)

        with pytest.raises(ProfileError, match="symbolic link|reparse|changed"):
            load_profile(pdir)

    @pytest.mark.parametrize(
        "needle, replacement, message",
        [
            ("max_bytes = 4096", "max_bytes = 65537", "max_bytes"),
            ("data_offset = 0", "data_offset = 4097", "data_offset"),
            ('mode = "passthrough"', 'mode = "unknown"', "assembly mode"),
        ],
    )
    def test_target_driving_bounds_are_rejected(
        self,
        profiles_root: Path,
        needle: str,
        replacement: str,
        message: str,
    ) -> None:
        body = minimal_toml().replace(needle, replacement)
        if needle == "data_offset = 0":
            body = body.replace("[hook.assembly]", "data_offset = 4097\n[hook.assembly]")
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match=message):
            load_profile(pdir)


class TestExecutableIdentity:
    def test_selection_hashes_actual_executable_bytes(
        self, ranks: tuple[Path, Path], tmp_path: Path
    ) -> None:
        executable = tmp_path / "Game.exe"
        executable.write_bytes(b"deterministic synthetic executable\x00\x01")
        digest = hashlib.sha256(executable.read_bytes()).hexdigest()
        write_profile(ranks[1], "pc-pinned", minimal_toml("pc-pinned", known_sha256=[digest]))

        selected = select_profile(ranks, executable_path=executable, arch="ia32")

        assert selected.id == "pc-pinned"
        assert selected.rank == 1

    def test_actual_executable_hash_mismatch_is_rejected(
        self, ranks: tuple[Path, Path], tmp_path: Path
    ) -> None:
        executable = tmp_path / "Game.exe"
        executable.write_bytes(b"different deterministic executable")
        write_profile(ranks[0], "pc-pinned", minimal_toml("pc-pinned", known_sha256=["0" * 64]))

        with pytest.raises(ProfileError, match="no profile"):
            select_profile(ranks, executable_path=executable, arch="ia32")

    def test_missing_executable_cannot_be_selected(
        self, ranks: tuple[Path, Path], tmp_path: Path
    ) -> None:
        with pytest.raises(ProfileError, match="cannot hash executable"):
            select_profile(ranks, executable_path=tmp_path / "missing.exe", arch="ia32")


class TestEveryRankTier:
    @pytest.mark.parametrize("winning_rank", [0, 1])
    def test_each_documented_rank_can_win(
        self, ranks: tuple[Path, Path], winning_rank: int
    ) -> None:
        write_profile(
            ranks[winning_rank],
            f"pc-rank-{winning_rank}",
            minimal_toml(f"pc-rank-{winning_rank}"),
        )

        selected = select_profile(
            ranks,
            executable_name="Game.exe",
            arch="ia32",
            sha256=None,
        )

        assert selected.id == f"pc-rank-{winning_rank}"
        assert selected.rank == winning_rank

    def test_higher_rank_wins_before_lower_rank_ambiguity(
        self, ranks: tuple[Path, Path]
    ) -> None:
        write_profile(ranks[0], "pc-user", minimal_toml("pc-user"))
        write_profile(ranks[1], "pc-bundled-a", minimal_toml("pc-bundled-a"))
        write_profile(ranks[1], "pc-bundled-b", minimal_toml("pc-bundled-b"))

        selected = select_profile(
            ranks,
            executable_name="Game.exe",
            arch="ia32",
            sha256=None,
        )

        assert selected.id == "pc-user"
        assert selected.rank == 0


class TestDefaultProfileHierarchy:
    def test_caller_config_root_precedes_packaged_profiles(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        config_root = tmp_path / "config"
        packaged = tmp_path / "installed" / "beehook" / "profiles"
        config_root.mkdir()
        packaged.mkdir(parents=True)
        monkeypatch.setattr(
            profile_module,
            "packaged_profiles_root",
            lambda: packaged,
        )

        roots = profile_search_roots(config_root=config_root)

        assert roots == (
            config_root / "beehook" / "profiles",
            packaged,
        )

    def test_windows_hierarchy_uses_appdata(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        appdata = tmp_path / "AppData" / "Roaming"
        packaged = tmp_path / "installed" / "beehook" / "profiles"
        appdata.mkdir(parents=True)
        packaged.mkdir(parents=True)
        monkeypatch.setattr(profile_module.sys, "platform", "win32")
        monkeypatch.setenv("APPDATA", os.fspath(appdata))
        monkeypatch.setattr(
            profile_module,
            "packaged_profiles_root",
            lambda: packaged,
        )

        assert profile_search_roots() == (
            appdata / "beehook" / "profiles",
            packaged,
        )

    def test_hierarchy_rank_order_drives_selection(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        config_root = tmp_path / "config"
        user = config_root / "beehook" / "profiles"
        packaged = tmp_path / "installed" / "beehook" / "profiles"
        user.mkdir(parents=True)
        packaged.mkdir(parents=True)
        write_profile(user, "pc-user", minimal_toml("pc-user"))
        write_profile(packaged, "pc-packaged", minimal_toml("pc-packaged"))
        monkeypatch.setattr(
            profile_module,
            "packaged_profiles_root",
            lambda: packaged,
        )

        selected = select_profile(
            profile_search_roots(config_root=config_root),
            executable_name="Game.exe",
            arch="ia32",
        )

        assert selected.id == "pc-user"
        assert selected.rank == 0

    @pytest.mark.parametrize("bad_root_kind", ["config-symlink", "profiles-symlink", "file"])
    def test_hierarchy_rejects_invalid_or_symlinked_user_roots(
        self,
        bad_root_kind: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        real_config = tmp_path / "real-config"
        real_config.mkdir()
        config_root = real_config
        if bad_root_kind == "config-symlink":
            config_root = tmp_path / "config-link"
            config_root.symlink_to(real_config, target_is_directory=True)
        elif bad_root_kind == "profiles-symlink":
            target = tmp_path / "profiles-target"
            target.mkdir()
            (config_root / "beehook").mkdir()
            (config_root / "beehook" / "profiles").symlink_to(
                target,
                target_is_directory=True,
            )
        else:
            (config_root / "beehook").mkdir()
            (config_root / "beehook" / "profiles").write_text(
                "not a directory",
                encoding="utf-8",
            )
        packaged = tmp_path / "packaged"
        packaged.mkdir()
        monkeypatch.setattr(
            profile_module,
            "packaged_profiles_root",
            lambda: packaged,
        )

        with pytest.raises(ProfileError, match="root|symbolic link|directory"):
            profile_search_roots(config_root=config_root)

    def test_selection_rejects_a_symlinked_rank_root(self, tmp_path: Path) -> None:
        real = tmp_path / "real"
        real.mkdir()
        root = tmp_path / "linked"
        root.symlink_to(real, target_is_directory=True)

        with pytest.raises(ProfileError, match="symbolic link"):
            select_profile(
                (root,),
                executable_name="Game.exe",
                arch="ia32",
            )
