"""Read core metadata headers shared by wheels and source distributions."""

from __future__ import annotations

__all__ = ["metadata_header_block", "requires_python_header"]


def metadata_header_block(text: str) -> str:
    """Keep the headers through the first blank line, preserving line endings."""
    if text.startswith(("\r", "\n")):
        return text[:2] if text.startswith("\r\n") else text[:1]

    lf = text.find("\n\n")
    end = len(text) if lf == -1 else lf + 2
    if text.find("\r", 0, end) == -1:
        return text[:end]

    # A CR starts a blank line after LF or bare CR. A single CRLF is one
    # line ending, so include its LF only after locating the blank line.
    for separator in ("\n\r", "\r\r"):
        start = text.find(separator, 0, end)
        if start != -1:
            end = start + 2

    if text.startswith("\r\n", end - 1):
        end += 1
    return text[:end]


def requires_python_header(text: str) -> str | None:
    """Read the first Requires-Python field without parsing the description."""
    # Defer the email package until a local artifact needs a header lookup.
    from email.parser import HeaderParser  # noqa: PLC0415

    message = HeaderParser().parsestr(metadata_header_block(text))
    value = message.get("Requires-Python")
    return value if isinstance(value, str) else None
