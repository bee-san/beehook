"""Report-once diagnostic collection.

Textractor's report-once rule (plan Part 5): each distinct ``(code, hook_id,
call_site)`` violation logs once with a running count, so a wrong descriptor on
a per-glyph hook cannot flood the log.
"""

from __future__ import annotations

from dataclasses import dataclass

from .model import Diagnostic, DiagLevel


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
        hook_id: str = "",
        call_site: str = "",
    ) -> bool:
        """Record a diagnostic. Returns True iff this is the first of its key."""
        key = (code, hook_id, call_site)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _Entry(
                Diagnostic(level, code, message, hook_id, call_site), 1
            )
            self._order.append(key)
            return True
        entry.count += 1
        return False

    def count(self, code: str, *, hook_id: str = "", call_site: str = "") -> int:
        entry = self._entries.get((code, hook_id, call_site))
        return entry.count if entry else 0

    def emitted(self) -> tuple[Diagnostic, ...]:
        return tuple(self._entries[k].diagnostic for k in self._order)

    def __len__(self) -> int:
        return len(self._order)
