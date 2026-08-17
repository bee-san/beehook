"""Bridge the QuickJS agent's Node test suite into ``pytest``.

The generic acquisition agent (``src/beehook/agent/agent.js``) runs inside a
target under Frida's QuickJS runtime, so it cannot be unit-tested from Python
directly. Its behaviour is proven by a Node ``--test`` suite driving the agent
against a synthetic Frida world (``tests/agent/*.test.mjs`` +
``tests/agent/harness.mjs`` + ``tests/agent/frida_stub.mjs``).

This module makes the project's single ``pytest`` command exercise that suite
too, so ``Full suite passes`` in the card's acceptance covers the agent. When
Node is unavailable the JS suite is *skipped*, never silently passed — a green
Python run on a Node-less runner must not be mistaken for agent coverage.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_AGENT_JS = _REPO_ROOT / "src" / "beehook" / "agent" / "agent.js"
_AGENT_TESTS = _REPO_ROOT / "tests" / "agent"


def _node() -> str | None:
    return shutil.which("node")


def test_agent_js_exists() -> None:
    """The injected agent script must be present for the JS suite to load it."""
    assert _AGENT_JS.is_file(), f"missing agent script at {_AGENT_JS}"


def test_agent_test_files_present() -> None:
    """Guard against an empty JS suite masquerading as coverage."""
    test_files = sorted(_AGENT_TESTS.glob("*.test.mjs"))
    assert test_files, "no *.test.mjs files found for the QuickJS agent"


@pytest.mark.skipif(_node() is None, reason="node runtime not available on this runner")
def test_agent_js_suite_passes() -> None:
    """Run ``node --test tests/agent/*.test.mjs`` and require a clean pass.

    Node's test runner exits non-zero on any failing subtest, so a zero exit is
    the authoritative signal. We surface stdout/stderr on failure so a broken
    agent shows up in the pytest output, not just as an opaque exit code.
    """
    node = _node()
    assert node is not None  # narrowed by skipif
    # Pass the test files explicitly: Node's bare-directory form treats the path
    # as a single module on some versions, so enumerate the suite ourselves.
    test_files = sorted(str(p) for p in _AGENT_TESTS.glob("*.test.mjs"))
    assert test_files, "no *.test.mjs files found for the QuickJS agent"
    proc = subprocess.run(
        [node, "--test", *test_files],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=300,
    )
    combined = proc.stdout + "\n" + proc.stderr
    assert proc.returncode == 0, f"agent JS suite failed (exit {proc.returncode}):\n{combined}"
    # Sanity: the run must have actually executed tests, not no-op'd.
    assert "# pass" in combined, f"no TAP summary in node output:\n{combined}"
    assert "# fail 0" in combined, f"agent JS suite reported failures:\n{combined}"
