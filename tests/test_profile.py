"""Tests for the profile loader and hash-gated selection (profile.py).

The profile is untrusted data authored by a human who may have made a mistake
or typed a hostile path. Validation runs over the WHOLE file before anything is
resolved, and refuses with a specific reason rather than degrading (plan Part 2,
D6/D16). Selection is fail-closed: exactly one profile must match by executable
identity or the host refuses.
"""

from __future__ import annotations

import pytest

from beehook.profile import (
    Profile,
    ProfileError,
    load_profile,
    select_profile,
)
from tests.conftest import OTHER_HASH, VALID_HASH, minimal_toml, write_profile


class TestValidLoad:
    def test_minimal_profile_loads(self, profiles_root):
        pdir = write_profile(profiles_root, "pc-example-steam", minimal_toml())
        prof = load_profile(pdir)
        assert isinstance(prof, Profile)
        assert prof.id == "pc-example-steam"
        assert prof.arch == "ia32"
        assert prof.engine == "example"
        assert len(prof.hooks) == 1
        assert prof.hooks[0].hook_id == "dialogue"

    def test_toml_sha256_recorded(self, profiles_root):
        pdir = write_profile(profiles_root, "pc-example-steam", minimal_toml())
        prof = load_profile(pdir)
        assert len(prof.toml_sha256) == 64
        int(prof.toml_sha256, 16)  # is hex

    def test_standard_encoding_alias_is_stored_canonically(self, profiles_root):
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(encoding="utf_16_le"),
        )

        assert load_profile(pdir).hooks[0].encoding == "utf-16-le"

    def test_table_fallback_encoding_is_stored_canonically(self, profiles_root):
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(encoding="table:game.tbl|mskanji"),
            extra_files={"game.tbl": "41=A\n"},
        )

        assert load_profile(pdir).hooks[0].encoding == "table:game.tbl|cp932"


class TestManifestValidation:
    @pytest.mark.parametrize(
        "body, message",
        [
            (minimal_toml(schema=2), "schema"),
            (minimal_toml(profile_id="wrong-id"), "directory"),
            (minimal_toml(known_sha256=["not-a-hash"]), "sha256"),
        ],
    )
    def test_invalid_profile_is_rejected(self, profiles_root, body, message):
        pdir = write_profile(profiles_root, "pc-example-steam", body)
        with pytest.raises(ProfileError, match=message):
            load_profile(pdir)

    def test_fixed_rva_requires_hash_pin(self, profiles_root):
        hook = '''
        [[hook]]
        id = "dialogue"
        resolve = { mode = "rva", module = "Game.exe", rva = "0x1000" }
        '''
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(hook_block=hook),
        )
        with pytest.raises(ProfileError, match="hash pin"):
            load_profile(pdir)

    def test_resource_symlink_cannot_escape_profile_directory(self, profiles_root, tmp_path):
        outside = tmp_path / "outside.py"
        outside.write_text("def decode(data): return data", encoding="utf-8")
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(encoding="decoder:decoder.py"),
        )
        (pdir / "decoder.py").symlink_to(outside)
        with pytest.raises(ProfileError, match="inside the profile directory"):
            load_profile(pdir)

    @pytest.mark.parametrize(
        ("fallback", "extra_files"),
        [
            ("decoder:decoder.py", {"decoder.py": "def decode(*args): return None\n"}),
            ("table:fallback.tbl", {"fallback.tbl": "41=A\n"}),
        ],
        ids=["profile-decoder", "nested-table"],
    )
    def test_table_fallback_must_be_a_standard_codec(
        self, profiles_root, fallback, extra_files
    ):
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(encoding=f"table:game.tbl|{fallback}"),
            extra_files={"game.tbl": "01=<WAIT>\n", **extra_files},
        )

        with pytest.raises(ProfileError, match="fallback|encoding"):
            load_profile(pdir)

    def test_boolean_hook_fields_refuse_string_values(self, profiles_root):
        hook = '''
        [[hook]]
        id = "dialogue"
        resolve = { mode = "signature", module = "Game.exe", pattern = "55 8b ec" }
        big_endian = "false"
        '''
        pdir = write_profile(
            profiles_root,
            "pc-example-steam",
            minimal_toml(hook_block=hook),
        )
        with pytest.raises(ProfileError, match="big_endian must be a boolean"):
            load_profile(pdir)

    @pytest.mark.parametrize(
        "evidence",
        [
            "",
            "\n[[meta.verified_on]]\n",
            (
                '\n[[meta.verified_on]]\ndate = "not-a-date"\n'
                f'by = "tester"\nsha256 = "{VALID_HASH}"\n'
            ),
        ],
        ids=["missing", "empty-entry", "malformed-entry"],
    )
    def test_verified_status_requires_structurally_valid_evidence(
        self, profiles_root, evidence
    ):
        body = minimal_toml().replace(
            'name = "Example Game"',
            f'name = "Example Game"\nstatus = "verified"{evidence}',
        )
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match="verified_on|evidence"):
            load_profile(pdir)

    def test_verified_status_accepts_complete_evidence(self, profiles_root):
        evidence = f'''
        [[meta.verified_on]]
        date = 2026-08-17
        by = "tester"
        sha256 = "{VALID_HASH}"
        scenes = ["one-line"]
        beehook = "0.1.0"
        '''
        body = minimal_toml().replace(
            'name = "Example Game"',
            f'name = "Example Game"\nstatus = "verified"\n{evidence}',
        )
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        assert load_profile(pdir).name == "Example Game"

    def test_verified_evidence_date_rejects_a_datetime(self, profiles_root):
        evidence = f'''
        [[meta.verified_on]]
        date = 2026-08-17T12:00:00Z
        by = "tester"
        sha256 = "{VALID_HASH}"
        '''
        body = minimal_toml().replace(
            'name = "Example Game"',
            f'name = "Example Game"\nstatus = "verified"\n{evidence}',
        )
        pdir = write_profile(profiles_root, "pc-example-steam", body)

        with pytest.raises(ProfileError, match="date"):
            load_profile(pdir)


class TestSelection:
    def test_hash_gated_profile_is_selected(self, ranks):
        user, bundled = ranks
        write_profile(
            bundled,
            "pc-example-steam",
            minimal_toml(known_sha256=[VALID_HASH]),
        )
        profile = select_profile(
            (user, bundled),
            executable_name="game.EXE",
            arch="ia32",
            sha256=VALID_HASH.upper(),
        )
        assert profile.id == "pc-example-steam"
        assert profile.rank == 1

    def test_wrong_hash_is_rejected(self, ranks):
        user, bundled = ranks
        write_profile(
            bundled,
            "pc-example-steam",
            minimal_toml(known_sha256=[VALID_HASH]),
        )
        with pytest.raises(ProfileError, match="no profile"):
            select_profile(
                (user, bundled),
                executable_name="Game.exe",
                arch="ia32",
                sha256=OTHER_HASH,
            )

    def test_first_matching_rank_wins(self, ranks):
        user, bundled = ranks
        write_profile(user, "pc-user", minimal_toml("pc-user"))
        write_profile(bundled, "pc-bundled", minimal_toml("pc-bundled"))
        selected = select_profile(
            (user, bundled),
            executable_name="Game.exe",
            arch="ia32",
            sha256=None,
        )
        assert selected.id == "pc-user"
        assert selected.rank == 0

    def test_ambiguous_profiles_in_one_rank_are_rejected(self, ranks):
        user, bundled = ranks
        write_profile(user, "pc-one", minimal_toml("pc-one"))
        write_profile(user, "pc-two", minimal_toml("pc-two"))
        with pytest.raises(ProfileError, match="multiple profiles"):
            select_profile(
                (user, bundled),
                executable_name="Game.exe",
                arch="ia32",
                sha256=None,
            )
