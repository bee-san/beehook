"""Bridge the ``beehook-audio`` native helper's portable checks into ``pytest``.

The Windows WASAPI process-loopback capture (``native/beehook-audio/main.cpp``)
can only *run* on a Windows 10 Build 20348+ host with an audio device, so it is
exercised end to end only on a Windows integration runner. But the helper is
deliberately split so its whole contract — argument parsing, the frozen
exit-code table, the ``{"event":"format",...}`` handshake line, and the s16le
frame layout — lives in a platform-independent header (``args.h``) that compiles
and runs anywhere. This module makes the project's single ``pytest`` command:

* assert every helper source file exists (so the build target can't silently
  vanish and take Windows audio with it),
* compile and run the portable ``test_args.cpp`` suite with whatever C++
  compiler the runner has, requiring its TAP ``# pass N`` / ``# fail 0`` summary,
* compile ``main.cpp`` in its non-Windows configuration to prove the ``_WIN32``
  guard keeps the translation unit building cross-platform, and
* run that non-Windows build and require exit code 4 (unsupported OS) with a
  ``fatal`` NDJSON line — the frozen degradation contract that lets
  ``capture.py`` report ``status: "none"`` instead of hanging on a non-Windows
  box.

When no C++ compiler is available the compile/run checks are *skipped*, never
silently passed: a green Python run on a compiler-less runner must not be
mistaken for helper coverage. Windows-only capture status stays explicit.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HELPER_DIR = _REPO_ROOT / "native" / "beehook-audio"
_ARGS_H = _HELPER_DIR / "args.h"
_TEST_ARGS = _HELPER_DIR / "test_args.cpp"
_MAIN = _HELPER_DIR / "main.cpp"
_CMAKE = _HELPER_DIR / "CMakeLists.txt"

# Frozen exit codes (mirror of args.h / capture.py) the portable tests rely on.
_EXIT_UNSUPPORTED_OS = 4


def _windows_only_toolchain(platform: str) -> bool:
    return platform.startswith("win")


# The two "non-Windows configuration" tests below compile main.cpp's non-_WIN32
# stub. That stub is a Linux/mac concept: on a Windows host the only C++ compiler
# is a Win32 toolchain (the runner's `c++` is MinGW), whose own runtime headers
# hard-error with "Only Win32 target is supported!" if _WIN32 is undefined, so
# the non-Windows branch simply cannot be built there. The stub is proven on the
# Linux/mac CI legs; the real WASAPI main.cpp is proven by the Windows MSVC
# CMake/CTest job. Skip the stub-compile tests on Windows rather than ask a
# Win32-only toolchain to do the impossible.
_IS_WINDOWS = _windows_only_toolchain(sys.platform)


def _cxx() -> str | None:
    for name in ("c++", "g++", "clang++"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _compile(cxx: str, source: Path, out: Path, *, extra: tuple[str, ...] = ()) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [cxx, "-std=c++17", "-I", str(_HELPER_DIR), *extra, str(source), "-o", str(out)],
        cwd=str(_HELPER_DIR),
        capture_output=True,
        text=True,
        timeout=300,
    )


def test_helper_sources_present() -> None:
    """Every piece of the helper must exist so the build target is real."""
    for path in (_ARGS_H, _TEST_ARGS, _MAIN, _CMAKE):
        assert path.is_file(), f"missing helper source: {path}"


@pytest.mark.parametrize(
    ("platform", "must_skip"),
    [("win32", True), ("darwin", False), ("linux", False)],
)
def test_non_windows_stub_platform_gate(platform: str, must_skip: bool) -> None:
    assert _windows_only_toolchain(platform) is must_skip


@pytest.mark.skipif(_cxx() is None, reason="no C++ compiler available on this runner")
def test_portable_args_suite_passes(tmp_path: Path) -> None:
    """Compile + run ``test_args.cpp`` and require its clean TAP summary.

    The portable half of the helper carries the frozen host<->helper contract,
    so proving it here means ``Full suite passes`` covers argument parsing, the
    exit-code table, the format line, and the frame layout on every OS.
    """
    cxx = _cxx()
    assert cxx is not None  # narrowed by skipif
    binary = tmp_path / "test_args"
    build = _compile(cxx, _TEST_ARGS, binary)
    assert build.returncode == 0, f"test_args.cpp failed to compile:\n{build.stderr}"

    run = subprocess.run([str(binary)], capture_output=True, text=True, timeout=60)
    combined = run.stdout + "\n" + run.stderr
    assert run.returncode == 0, f"portable args suite failed:\n{combined}"
    assert "# pass" in combined, f"no TAP summary in helper test output:\n{combined}"
    assert "# fail 0" in combined, f"portable args suite reported failures:\n{combined}"


@pytest.mark.skipif(_cxx() is None, reason="no C++ compiler available on this runner")
@pytest.mark.skipif(
    _IS_WINDOWS,
    reason="non-Windows stub cannot be built by a Win32-only toolchain; proven on Linux/mac CI, "
    "while the real WASAPI main.cpp is proven by the Windows MSVC CMake/CTest job",
)
def test_main_compiles_cross_platform(tmp_path: Path) -> None:
    """``main.cpp`` must build in its non-Windows configuration on Linux/mac.

    The WASAPI/COM capture is compiled only when ``_WIN32`` is defined; on every
    other platform the translation unit must still compile down to a tiny stub,
    so ``compile with repository CI tooling`` holds on the Linux/mac CI runners.
    """
    cxx = _cxx()
    assert cxx is not None  # narrowed by skipif
    binary = tmp_path / "beehook-audio"
    build = _compile(cxx, _MAIN, binary)
    assert build.returncode == 0, f"main.cpp failed to compile cross-platform:\n{build.stderr}"


@pytest.mark.skipif(_cxx() is None, reason="no C++ compiler available on this runner")
@pytest.mark.skipif(
    _IS_WINDOWS,
    reason="non-Windows stub cannot be built by a Win32-only toolchain; proven on Linux/mac CI, "
    "while the real WASAPI main.cpp is proven by the Windows MSVC CMake/CTest job",
)
def test_main_non_windows_reports_unsupported_os(tmp_path: Path) -> None:
    """The non-Windows build must exit 4 and emit a fatal NDJSON line.

    Exit 4 is the frozen ``unsupported_os`` code ``capture.py`` maps to
    ``AudioUnavailable`` so a non-Windows host degrades audio to ``status:
    "none"`` instead of hanging waiting for a format line that never comes.
    """
    cxx = _cxx()
    assert cxx is not None  # narrowed by skipif
    binary = tmp_path / "beehook-audio"
    build = _compile(cxx, _MAIN, binary)
    assert build.returncode == 0, f"main.cpp failed to compile cross-platform:\n{build.stderr}"

    run = subprocess.run(
        [str(binary), "--pid", "1234"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == _EXIT_UNSUPPORTED_OS, (
        f"non-Windows helper must exit {_EXIT_UNSUPPORTED_OS} (unsupported_os), "
        f"got {run.returncode}\nstdout={run.stdout!r}\nstderr={run.stderr!r}"
    )
    # A machine-readable fatal line on stderr, and never any PCM on stdout.
    assert '"event":"fatal"' in run.stderr, f"expected a fatal NDJSON line, got:\n{run.stderr!r}"
    assert '"reason":"unsupported_os"' in run.stderr, f"wrong fatal reason:\n{run.stderr!r}"
    assert run.stdout == "", f"non-Windows helper must not emit PCM, got {run.stdout!r}"


@pytest.mark.skipif(_cxx() is None, reason="no C++ compiler available on this runner")
@pytest.mark.skipif(
    _IS_WINDOWS,
    reason="the real Windows probe is built by the MSVC CMake/CTest job",
)
def test_probe_fails_closed_off_windows(tmp_path: Path) -> None:
    cxx = _cxx()
    assert cxx is not None
    binary = tmp_path / "beehook-audio"
    build = _compile(cxx, _MAIN, binary)
    assert build.returncode == 0, f"main.cpp failed to compile cross-platform:\n{build.stderr}"

    run = subprocess.run(
        [str(binary), "--probe"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == _EXIT_UNSUPPORTED_OS
    assert '"reason":"unsupported_os"' in run.stderr
