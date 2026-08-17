from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tomllib
import zipfile

import pytest

from tests.conftest import REPO_ROOT

PROFILE_ID = "mages-steins-gate-steam"
PROFILE_FILES = {
    "profile.toml",
    "decoder.py",
    "charset.txt",
    "compound.map",
    "NOTICE.md",
    "EVIDENCE.md",
}


@pytest.fixture(scope="module")
def built_wheel(tmp_path_factory: pytest.TempPathFactory) -> Path:
    output = tmp_path_factory.mktemp("wheel")
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "build",
            "--wheel",
            "--outdir",
            os.fspath(output),
        ],
        cwd=REPO_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    wheels = tuple(output.glob("beehook-*.whl"))
    assert len(wheels) == 1
    return wheels[0]


def test_wheel_contains_the_complete_mages_profile_once(built_wheel: Path) -> None:
    prefix = f"beehook/profiles/{PROFILE_ID}/"
    expected = {prefix + name for name in PROFILE_FILES}

    with zipfile.ZipFile(built_wheel) as archive:
        names = archive.namelist()

    assert expected <= set(names)
    assert {name.removeprefix(prefix) for name in names if name.startswith(prefix)} == PROFILE_FILES
    assert not any(name.startswith("profiles/") for name in names)


def test_project_and_wheel_do_not_claim_a_repository_license(
    built_wheel: Path,
) -> None:
    project = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")

    assert "license" not in project
    assert "live acquisition not implemented" in project["description"].lower()
    assert not tuple(REPO_ROOT.glob("LICENSE*"))
    assert "beehook itself currently ships no `LICENSE`" in readme

    with zipfile.ZipFile(built_wheel) as archive:
        metadata_name = next(
            name for name in archive.namelist() if name.endswith(".dist-info/METADATA")
        )
        metadata = archive.read(metadata_name).decode("utf-8")
        names = archive.namelist()

    assert "\nLicense:" not in metadata
    assert not any("/licenses/" in name.lower() for name in names)


def test_extracted_wheel_profile_api_loads_mages_profile(
    built_wheel: Path,
    tmp_path: Path,
) -> None:
    extracted = tmp_path / "installed"
    with zipfile.ZipFile(built_wheel) as archive:
        archive.extractall(extracted)

    script = f"""
import json
import struct
import sys

sys.path.insert(0, {os.fspath(extracted)!r})

from beehook.decode import DecodeContext, load_charset_tables, load_profile_decoder
from beehook.profile import load_profile, packaged_profiles_root

root = packaged_profiles_root()
profile = load_profile(root / {PROFILE_ID!r})
tables = load_charset_tables(profile.directory, overrides=None)
decoder = load_profile_decoder(profile.directory, "decoder.py")
decoded = decoder.decode(
    struct.pack("<3H", 0x0048, 0x0049, 0x8003),
    tables,
    DecodeContext(hook_id="dialogue", encoding="decoder:decoder.py"),
)
print(json.dumps({{"id": profile.id, "text": decoded.text, "root": str(root)}}))
"""
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stdout + completed.stderr
    report = json.loads(completed.stdout)
    assert report["id"] == PROFILE_ID
    assert report["text"] == "HI"
    assert Path(report["root"]) == extracted / "beehook" / "profiles"
