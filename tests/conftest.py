"""Shared pytest fixtures/helpers for beehook host-side tests."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

VALID_HASH = "9f2c" + "a" * 58 + "b4"  # 64 lowercase hex chars
assert len(VALID_HASH) == 64


def write_profile(root: Path, profile_id: str, toml_body: str,
                  *, extra_files: dict[str, str] | None = None) -> Path:
    """Create ``root/<profile_id>/profile.toml`` and return the profile dir."""
    pdir = root / profile_id
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "profile.toml").write_text(textwrap.dedent(toml_body), encoding="utf-8")
    for name, content in (extra_files or {}).items():
        fpath = pdir / name
        fpath.parent.mkdir(parents=True, exist_ok=True)
        fpath.write_text(content, encoding="utf-8")
    return pdir


def minimal_toml(profile_id: str = "pc-example-steam", *, arch: str = "ia32",
                 exe: str = "Game.exe", known_sha256: list[str] | None = None,
                 extra: str = "") -> str:
    hashes = ""
    if known_sha256 is not None:
        joined = ", ".join(f'"{h}"' for h in known_sha256)
        hashes = f"known_sha256 = [{joined}]\n"
    return f'''
        schema = 1
        id = "{profile_id}"
        engine = "example"

        [meta]
        name = "Example Game"

        [target]
        arch = "{arch}"
        module = "{exe}"
        executable_names = ["{exe}"]
        {hashes}
        [defaults]
        encoding = "cp932"
        max_bytes = 4096

        [[hook]]
        id = "dialogue"
        resolve = {{ mode = "signature", module = "{exe}", pattern = "55 8b ec" }}

        [hook.assembly]
        mode = "passthrough"
        {extra}
    '''


@pytest.fixture
def profiles_root(tmp_path: Path) -> Path:
    d = tmp_path / "profiles"
    d.mkdir()
    return d
