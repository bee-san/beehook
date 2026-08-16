"""Shared pytest fixtures/helpers for beehook host-side tests."""

from __future__ import annotations

import hashlib
import textwrap
from pathlib import Path

import pytest

# A syntactically valid 64-char lowercase-hex SHA-256.
VALID_HASH = "9f2c" + "a" * 58 + "b4"
assert len(VALID_HASH) == 64
OTHER_HASH = "1a2b" + "c" * 58 + "d3"
assert len(OTHER_HASH) == 64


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
                 exe: str = "Game.exe", engine: str = "example",
                 known_sha256: list[str] | None = None,
                 encoding: str = "cp932",
                 schema: int = 1,
                 hook_block: str | None = None,
                 extra: str = "") -> str:
    """Return a minimal but complete ``profile.toml`` body.

    ``hook_block`` overrides the single default signature hook when provided.
    ``extra`` is appended verbatim at top level (e.g. a second ``[[hook]]``).
    """
    hashes = ""
    if known_sha256 is not None:
        joined = ", ".join(f'"{h}"' for h in known_sha256)
        hashes = f"known_sha256 = [{joined}]\n"
    if hook_block is None:
        hook_block = f'''
        [[hook]]
        id = "dialogue"
        resolve = {{ mode = "signature", module = "{exe}", pattern = "55 8b ec" }}

        [hook.assembly]
        mode = "passthrough"
        '''
    return f'''
        schema = {schema}
        id = "{profile_id}"
        engine = "{engine}"

        [meta]
        name = "Example Game"

        [target]
        arch = "{arch}"
        module = "{exe}"
        executable_names = ["{exe}"]
        {hashes}
        [defaults]
        encoding = "{encoding}"
        max_bytes = 4096
        {textwrap.dedent(hook_block)}
        {textwrap.dedent(extra)}
    '''


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# Repo root and the bundled profiles/ directory, anchored to this file so tests
# pass regardless of the working directory pytest is invoked from.
REPO_ROOT = Path(__file__).resolve().parent.parent
PROFILE_ROOT = REPO_ROOT / "profiles"


@pytest.fixture
def profiles_root(tmp_path: Path) -> Path:
    d = tmp_path / "profiles"
    d.mkdir()
    return d


@pytest.fixture
def ranks(tmp_path: Path) -> tuple[Path, Path]:
    """Return (user_rank, bundled_rank) directories, user winning."""
    user = tmp_path / "user" / "profiles"
    bundled = tmp_path / "pkg" / "profiles"
    user.mkdir(parents=True)
    bundled.mkdir(parents=True)
    return user, bundled
