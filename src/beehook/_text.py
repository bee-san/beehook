"""String bounds that match JavaScript's UTF-16 ``String.length``."""

from __future__ import annotations


def utf16_code_units(text: str, *, stop_after: int | None = None) -> int:
    """Count UTF-16 code units without allocating an encoded copy.

    Python can contain lone surrogate code points, but they are not valid scalar
    values for the JSON/UTF-8 wire. Refuse them at the same boundary that applies
    the consumer's JavaScript ``String.length`` limits.
    """
    units = 0
    for character in text:
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("text must not contain unpaired surrogates")
        units += 2 if codepoint > 0xFFFF else 1
        if stop_after is not None and units > stop_after:
            return units
    return units


def truncate_utf16(text: str, max_units: int) -> str:
    """Return the longest prefix no longer than ``max_units`` UTF-16 units."""
    used = 0
    end = 0
    for end, character in enumerate(text, start=1):
        codepoint = ord(character)
        if 0xD800 <= codepoint <= 0xDFFF:
            raise ValueError("text must not contain unpaired surrogates")
        width = 2 if codepoint > 0xFFFF else 1
        if used + width > max_units:
            return text[: end - 1]
        used += width
    return text[:end]
