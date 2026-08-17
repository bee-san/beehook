from __future__ import annotations

import re

from tests.conftest import REPO_ROOT

CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"


def test_python_ci_matrix_covers_all_supported_host_operating_systems() -> None:
    workflow = CI_WORKFLOW.read_text(encoding="utf-8")
    match = re.search(r"^\s+os:\s*\[([^\]]+)\]\s*$", workflow, re.MULTILINE)
    assert match is not None

    runners = {item.strip() for item in match.group(1).split(",")}
    assert runners == {"ubuntu-latest", "macos-latest", "windows-latest"}
    assert "python -m pytest" in workflow


def test_readme_keeps_live_windows_and_real_game_verification_unclaimed() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    normalized = " ".join(readme.split())

    assert "`attach`, `hook`, and `profiles` are declared stubs" in readme
    assert "no `attach`/`spawn` against a live process has been performed or verified" in normalized
    assert "not a live game workflow" in normalized
    assert "beehook itself currently ships no `LICENSE`" in readme
