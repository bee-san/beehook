"""Platform-neutral command-line entrypoint.

Exit codes are stable contract:

* ``0``  success
* ``2``  usage error (argparse's own convention, kept)
* ``3``  a subcommand is not implemented in this build yet
* ``4``  a deterministic synthetic workflow failed
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import platform
import sys
from collections.abc import Sequence
from typing import Any

from . import SCHEMA_MAX, __version__
from .diagnostics import DiagnosticCode
from .egress import CoordinateTier, line_frame
from .synthetic import run_synthetic_workflow

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_IMPLEMENTED = 3
EXIT_SYNTHETIC_FAILED = 4

_ACQUISITION_COMMANDS = ("attach", "hook", "profiles")
_STUB_HELP = {
    "attach": "stub; not implemented (live attach exits 3)",
    "hook": "stub; not implemented (live H-code hook exits 3)",
    "profiles": "stub; not implemented (profile listing exits 3)",
}
_SYNTHETIC_SCENARIOS = (
    "successful_read",
    "partial_read",
    "invalid_range",
    "target_change",
)
_ACTIONS = {
    DiagnosticCode.CONFIGURATION.value: "Validate the profile and command configuration.",
    DiagnosticCode.IDENTITY.value: (
        "Verify the target executable and select a matching hash-pinned profile."
    ),
    DiagnosticCode.BOUNDS.value: "Correct the hook range so it remains inside the target module.",
    DiagnosticCode.DECODE.value: "Verify the profile encoding and captured byte bounds.",
    DiagnosticCode.ASSEMBLY.value: "Verify the profile line-assembly settings.",
    DiagnosticCode.PLATFORM_CAPABILITY.value: (
        "Run acquisition commands on Windows with the required optional dependencies."
    ),
}


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser. Kept importable so tests can exercise it."""
    parser = argparse.ArgumentParser(
        prog="beehook",
        description=(
            "OCRless text hooker host-side core for Windows PC visual novels; "
            "live acquisition is not implemented."
        ),
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"beehook {__version__} (profile schema max {SCHEMA_MAX})",
    )
    sub = parser.add_subparsers(dest="command", metavar="command")

    p_attach = sub.add_parser(
        "attach",
        help=_STUB_HELP["attach"],
        description=(
            "Stub command: live target attachment is not implemented in this "
            "build; a runtime invocation exits with status 3."
        ),
    )
    src = p_attach.add_mutually_exclusive_group()
    src.add_argument("--pid", type=int, help="future process selector (stub only)")
    src.add_argument("--exe", help="future executable selector (stub only)")
    p_attach.add_argument(
        "--spawn",
        action="store_true",
        help="future spawn mode (stub only)",
    )
    p_attach.add_argument(
        "--clipboard",
        action="store_true",
        help="future clipboard mode (stub only)",
    )

    p_hook = sub.add_parser(
        "hook",
        help=_STUB_HELP["hook"],
        description=(
            "Stub command: live ad-hoc H-code hooks are not implemented in "
            "this build; a runtime invocation exits with status 3."
        ),
    )
    p_hook.add_argument(
        "--hcode",
        required=True,
        help="future AGTH-style /H... hook code (stub only)",
    )

    sub.add_parser(
        "profiles",
        help=_STUB_HELP["profiles"],
        description=(
            "Stub command: profile listing is not implemented in this build; "
            "a runtime invocation exits with status 3."
        ),
    )
    sub.add_parser("doctor", help="report environment and package capabilities")
    p_synthetic = sub.add_parser(
        "synthetic",
        help="run a deterministic platform-neutral end-to-end target",
    )
    p_synthetic.add_argument(
        "--scenario",
        choices=_SYNTHETIC_SCENARIOS,
        default="successful_read",
        help="success or representative failure path to exercise",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns a process exit code; never raises for known paths."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return EXIT_OK

    if args.command == "doctor":
        _print_json(_doctor_report())
        return EXIT_OK

    if args.command == "synthetic":
        result = run_synthetic_workflow(args.scenario)
        if result.success:
            assert result.line is not None
            line = result.line
            frame = line_frame(
                process_path="synthetic://Game.exe",
                line=line,
                geometry=result.geometry,
            )
            expected_tier = (
                CoordinateTier.NATIVE_AND_OVERLAY
                if result.geometry is not None
                else CoordinateTier.TEXT_ONLY
            )
            assert frame.tier is expected_tier
            assert not frame.diagnostics
            _print_json(
                {
                    "command": "synthetic",
                    "scenario": result.scenario,
                    "status": "ok",
                    "event": {
                        "seq": line.seq,
                        "stream": str(line.stream),
                        "text": line.text,
                        "encoding": line.encoding,
                        "t_first_ms": line.t_first_ms,
                        "t_commit_ms": line.t_commit_ms,
                        "warnings": [_diagnostic(item) for item in line.warnings],
                    },
                    "frame": frame.frame,
                }
            )
            return EXIT_OK
        _print_json(
            {
                "command": "synthetic",
                "scenario": result.scenario,
                "status": "error",
                "diagnostics": [
                    _diagnostic(item, synthetic=True) for item in result.diagnostics
                ],
            }
        )
        return EXIT_SYNTHETIC_FAILED

    if args.command in _ACQUISITION_COMMANDS:
        parser.exit(
            EXIT_NOT_IMPLEMENTED,
            f"beehook: '{args.command}' is not implemented in this build yet\n",
        )

    # argparse rejects unknown subcommands before we get here.
    parser.print_help()  # pragma: no cover - unreachable with the current commands
    return EXIT_OK  # pragma: no cover


def _doctor_report() -> dict[str, Any]:
    windows = sys.platform == "win32"
    frida_available = importlib.util.find_spec("frida") is not None
    acquisition_implemented = False
    diagnostics: list[dict[str, str]] = []
    if not windows:
        diagnostics.append(
            {
                "level": "info",
                "code": DiagnosticCode.PLATFORM_CAPABILITY.value,
                "message": "Windows acquisition is unavailable on this platform",
                "action": "Use doctor and synthetic; acquisition is not implemented in this build.",
            }
        )
    elif not acquisition_implemented:
        diagnostics.append(
            {
                "level": "warn",
                "code": DiagnosticCode.PLATFORM_CAPABILITY.value,
                "message": "Windows acquisition is not implemented in this build",
                "action": "Use doctor and synthetic until the Windows backend is available.",
            }
        )
    return {
        "command": "doctor",
        "status": "ok",
        "version": __version__,
        "schema_max": SCHEMA_MAX,
        "python": platform.python_version(),
        "platform": sys.platform,
        "capabilities": {
            "platform_neutral_core": True,
            "windows_platform": windows,
            "windows_acquisition": windows and acquisition_implemented,
            "frida": frida_available,
        },
        "diagnostics": diagnostics,
    }


def _diagnostic(diagnostic: Any, *, synthetic: bool = False) -> dict[str, str]:
    action = _ACTIONS.get(
        diagnostic.code,
        "Review the diagnostic and profile settings.",
    )
    if synthetic and diagnostic.code == DiagnosticCode.PLATFORM_CAPABILITY.value:
        action = "Inspect the synthetic read fault; Windows APIs are not required."
    return {
        "code": diagnostic.code,
        "message": diagnostic.message,
        "action": action,
    }


def _print_json(value: dict[str, Any]) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
