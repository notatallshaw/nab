"""Read core metadata headers shared by wheels and source distributions."""

from __future__ import annotations

__all__ = ["metadata_header_block", "requires_python_header"]


def metadata_header_block(text: str) -> str:
    r"""Keep the headers through the first \n\n or \r\n\r\n, whichever comes first.

    If neither separator occurs, leave the text intact. A CRLF separator
    starting before the LF match can end no later than ``lf + 3``.
    """
    lf = text.find("\n\n")
    crlf = text.find("\r\n\r\n", 0, None if lf == -1 else lf + 3)
    if crlf != -1:
        return text[: crlf + 4]
    if lf != -1:
        return text[: lf + 2]

    return text


def requires_python_header(text: str) -> str | None:
    """Read the first Requires-Python field without parsing the description."""
    # Defer the email package until a local artifact needs a header lookup.
    from email.parser import HeaderParser  # noqa: PLC0415

    message = HeaderParser().parsestr(metadata_header_block(text))
    value = message.get("Requires-Python")
    return value if isinstance(value, str) else None
