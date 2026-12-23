"""The text of a message as typed on a command line: when it is too long to be meant, and how to pass one no shell reads.

A message is mail that every later reader of the ledger pays for, and the ledger is append-only and pushed. Backticks or
`$( )` inside double quotes run in the sender's shell, whose output then stands in the text: one such slip put 1,138 lines
of command output into a pushed message. Of 15,073 messages in a real ledger five were over either limit, that one included.
"""
from __future__ import annotations

import sys

MAX_BYTES = 6000
MAX_LINES = 50


def oversize(text: str) -> str:
    """Why this text is over the limit ("" when it is not)."""
    size, lines = len(text.encode("utf-8", "replace")), len(text.splitlines())
    if size <= MAX_BYTES and lines <= MAX_LINES:
        return ""
    return f"{size} bytes in {lines} line(s), the limit is {MAX_BYTES} bytes and {MAX_LINES} lines"


def long_flag(text: str) -> list[str]:
    """`--long` for a caller that passes on a text a person or shoal itself wrote, when the text needs it."""
    return ["--long"] if oversize(text) else []


def read(path: str) -> str:
    """The text in a file, or on stdin for `-`, without its last line break. Raises OSError or UnicodeDecodeError."""
    if path == "-":
        data = sys.stdin.buffer.read()
    else:
        with open(path, "rb") as f:
            data = f.read()
    return data.decode("utf-8").rstrip("\n")
