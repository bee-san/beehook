"""Importable CLI skeleton.

The full command surface (``attach`` / ``hook`` / ``profiles`` / ``doctor``,
plan Part 1) lands with the acquisition path. This card ships only the skeleton
the plan requires: an argument parser, subcommand stubs, and defined exit codes,
so ``python -m beehook`` runs on Linux with no Frida present and the entry point
declared in ``pyproject.toml`` (``beehook = "beehook.cli:main"``) resolves.

Exit codes are stable contract:

* ``0``  success
* ``2``  usage error (argparse's own convention, kept)
* ``3``  a subcommand is not implemented in this build yet
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from . import SCHEMA_MAX, __version__

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_NOT_IMPLEMENTED = 3

# Subcommands the plan defines; each is a not-yet-implemented stub in this card.
_ACQUISITION_COMMANDS = ("attach", "hook", "profiles", "doctor")


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser. Kept importable so tests can exercise it."""
    parser = argparse.ArgumentParser(
        prog="beehook",
        description="OCRless text hooker for Windows PC visual novels (host-side core).",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"beehook {__version__} (profile schema max {SCHEMA_MAX})",
    )
    sub = parser.add_subparsers(dest="command", metavar="command")

    p_attach = sub.add_parser("attach", help="attach to a running/spawned target (Windows)")
    src = p_attach.add_mutually_exclusive_group()
    src.add_argument("--pid", type=int, help="target process id")
    src.add_argument("--exe", help="target executable name")
    p_attach.add_argument("--spawn", action="store_true", help="spawn the target instead")
    p_attach.add_argument("--clipboard", action="store_true", help="also write committed lines to the clipboard")

    p_hook = sub.add_parser("hook", help="ad-hoc H-code hook, no profile")
    p_hook.add_argument("--hcode", required=True, help="an AGTH-style /H… hook code")

    sub.add_parser("profiles", help="list resolved profiles across the search ranks")
    sub.add_parser("doctor", help="environment diagnostics")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point. Returns a process exit code; never raises for known paths."""
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        return EXIT_OK

    if args.command in _ACQUISITION_COMMANDS:
        parser.exit(
            EXIT_NOT_IMPLEMENTED,
            f"beehook: '{args.command}' is not implemented in this build yet\n",
        )

    # argparse rejects unknown subcommands before we get here.
    parser.print_help()  # pragma: no cover - unreachable with the current commands
    return EXIT_OK  # pragma: no cover


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
