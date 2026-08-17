"""Report-once diagnostic collection.

Textractor's report-once rule (plan Part 5): each distinct ``(code, hook_id,
call_site)`` violation logs once with a running count, so a wrong descriptor on
a per-glyph hook cannot flood the log.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .bounds import BoundsError, require_module_rva
from .model import Diagnostic, DiagLevel


class DiagnosticCode(StrEnum):
    """Stable failure codes shared by the core, CLI, and tests."""

    CONFIGURATION = "configuration.failed"
    IDENTITY = "identity.failed"
    BOUNDS = "bounds.failed"
    DECODE = "decode.failed"
    ASSEMBLY = "assembly.failed"
    PLATFORM_CAPABILITY = "platform_capability.failed"


_FAILURE_MESSAGES = {
    DiagnosticCode.CONFIGURATION: "configuration could not be validated",
    DiagnosticCode.IDENTITY: "target identity could not be verified",
    DiagnosticCode.BOUNDS: "target data exceeded a validated bound",
    DiagnosticCode.DECODE: "captured bytes could not be decoded",
    DiagnosticCode.ASSEMBLY: "captured text could not be assembled",
    DiagnosticCode.PLATFORM_CAPABILITY: "required platform capability is unavailable",
}
_FAILURE_CODES = frozenset(code.value for code in DiagnosticCode)
_HOOK_ID = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
_ADDRESS_FRAGMENT = re.compile(r"(?:0x)?[0-9a-f]{8,}")


def failure_diagnostic(
    code: DiagnosticCode,
    *,
    hook_id: object = "",
    call_site: object = "",
) -> Diagnostic:
    """Create a sanitized diagnostic with a stable code and message.

    Failure diagnostics deliberately have no free-form detail field: target bytes,
    executable paths, PIDs, and live addresses therefore cannot accidentally become
    persisted diagnostic data. A call site is accepted only in module-relative form.
    """
    if not isinstance(code, DiagnosticCode):
        raise TypeError("code must be a DiagnosticCode")
    hook_id = _validated_hook_id(hook_id)
    call_site = _validated_call_site(call_site)
    return Diagnostic("error", code.value, _FAILURE_MESSAGES[code], hook_id, call_site)


def _validated_hook_id(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("hook_id must be a string")
    if value and (not _HOOK_ID.fullmatch(value) or _ADDRESS_FRAGMENT.search(value)):
        raise ValueError("hook_id must be a portable identifier without address data")
    return value


def _validated_call_site(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("call_site must be a string")
    if value:
        try:
            require_module_rva(value)
        except BoundsError as exc:
            raise ValueError("call_site must be module+0xRVA") from exc
    return value


@dataclass(slots=True)
class _Entry:
    diagnostic: Diagnostic
    count: int


class DiagnosticSink:
    """Collects diagnostics, suppressing repeats of the same key.

    The first occurrence of a ``(code, hook_id, call_site)`` key is retained;
    subsequent occurrences only increment its counter. ``emitted()`` returns
    the first-seen diagnostics in insertion order, and ``count(...)`` reports
    how many times a key fired.
    """

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str, str], _Entry] = {}
        self._order: list[tuple[str, str, str]] = []

    def report(
        self,
        level: DiagLevel,
        code: str,
        message: str,
        *,
        hook_id: object = "",
        call_site: object = "",
    ) -> bool:
        """Record a diagnostic. Returns True iff this is the first of its key."""
        if level not in ("info", "warn", "error"):
            raise ValueError("level must be info, warn, or error")
        if not isinstance(code, str) or not code or len(code) > 64:
            raise ValueError("code must be a non-empty string of at most 64 characters")
        if code in _FAILURE_CODES:
            raise ValueError("structured failure codes must use report_failure")
        if not isinstance(message, str) or not message or len(message) > 2000:
            raise ValueError("message must be a non-empty string of at most 2000 characters")
        hook_id = _validated_hook_id(hook_id)
        call_site = _validated_call_site(call_site)
        return self._record(Diagnostic(level, code, message, hook_id, call_site))

    def _record(self, diagnostic: Diagnostic) -> bool:
        key = (diagnostic.code, diagnostic.hook_id, diagnostic.call_site)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _Entry(diagnostic, 1)
            self._order.append(key)
            return True
        entry.count += 1
        return False

    def report_failure(
        self,
        code: DiagnosticCode,
        *,
        hook_id: str = "",
        call_site: str = "",
    ) -> bool:
        """Record one of the stable, sanitized core failure diagnostics."""
        diagnostic = failure_diagnostic(code, hook_id=hook_id, call_site=call_site)
        return self._record(diagnostic)

    def count(self, code: str, *, hook_id: str = "", call_site: str = "") -> int:
        entry = self._entries.get((code, hook_id, call_site))
        return entry.count if entry else 0

    def emitted(self) -> tuple[Diagnostic, ...]:
        return tuple(self._entries[k].diagnostic for k in self._order)

    def __len__(self) -> int:
        return len(self._order)
