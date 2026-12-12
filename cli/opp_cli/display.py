"""What opp prints to the owner's terminal: plain text only.

Setup files and server replies can hold terminal control characters (ESC, CR,
C1, bidi and zero-width format characters) that would redraw lines the owner
relies on, such as `O++ server:`. Everything opp prints passes through
SafeText, which writes those characters as visible escapes (`\\x1b`, `\\u202e`).
Values sent to O++ are never changed.
"""

from __future__ import annotations

import unicodedata
from typing import Any, TextIO

# Control (C0, DEL, C1), format (Cf: bidi, zero-width, tags) and line/paragraph separators.
UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def is_unsafe(char: str) -> bool:
    return unicodedata.category(char) in UNSAFE_CATEGORIES


def escape(text: str, keep: str = "") -> str:
    """text with every unsafe character except those in keep written as a visible escape."""
    return "".join(c if c in keep or not is_unsafe(c) else c.encode("unicode_escape").decode("ascii") for c in text)


def plain(value: Any) -> str:
    """One value inside a line: newlines and tabs are escaped too, so it can't start a line of its own."""
    return escape(str(value))


class SafeText:
    """A text stream that escapes everything unsafe except the newlines and tabs that lay out opp's own output."""

    def __init__(self, stream: TextIO):
        self.stream = stream

    def write(self, text: str) -> int:
        self.stream.write(escape(text, keep="\n\t"))
        return len(text)

    def __getattr__(self, name: str) -> Any:  # flush, isatty, encoding, fileno: the wrapped stream's
        return getattr(self.stream, name)
