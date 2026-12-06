"""URL forms suitable for diagnostic and serialized output."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit

__all__ = ["strip_userinfo", "url_for_diagnostic"]


def strip_userinfo(url: str) -> str:
    """Remove credential userinfo while retaining SSH logins and URL components."""
    parts = urlsplit(url)
    userinfo, sep, host = parts.netloc.rpartition("@")
    if not sep:
        return url

    # SSH uses the login name to identify the remote account.
    if parts.scheme.endswith("ssh"):
        login = userinfo.split(":", 1)[0]
        host = f"{login}@{host}"

    return urlunsplit(parts._replace(netloc=host))


def url_for_diagnostic(url: str) -> str:
    """Describe a URL without credentials, even when the URL cannot be parsed."""
    try:
        return strip_userinfo(url)
    except ValueError:
        return "<invalid URL>"
