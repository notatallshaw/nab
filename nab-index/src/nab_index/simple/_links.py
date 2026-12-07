"""Resolve and normalize links from Simple API project pages."""

from __future__ import annotations

__lazy_modules__ = ("urllib.parse",)

from urllib.parse import urlsplit, urlunsplit

from ._urljoin import join_url


def listing_base_url(index_url: str, package: str, page_url: str | None) -> str:
    """Return the URL a listing's relative entries resolve against.

    PEP 691: that is the package page, not the index root.
    """
    return page_url if page_url is not None else f"{index_url}{package}/"


def normalize_url(url: str) -> str:
    """Return ``urlunsplit(urlsplit(url))``, skipping a rebuild that returns ``url``.

    The parse still runs on every URL, so a malformed authority raises the
    same ``ValueError`` as the round trip.  A nonempty netloc reassembles
    as ``[scheme:]//netloc`` plus the remaining parts; when those parts and
    their separators add back up to ``len(url)``, the parse stripped no
    character and dropped no empty ``?``/``#`` marker, leaving an
    upper-cased scheme as the one length-preserving rewrite to rule out.
    """
    parts = urlsplit(url)
    scheme, netloc, path, query, fragment = parts
    if netloc:
        rebuilt_len = len(scheme) + len(netloc) + len(path) + 2
        if scheme:
            rebuilt_len += 1
        if query:
            rebuilt_len += 1 + len(query)
        if fragment:
            rebuilt_len += 1 + len(fragment)
        if rebuilt_len == len(url) and url.startswith(scheme):
            return url
    return urlunsplit(parts)


def _normalized_ascii_http_url(url: str) -> bool:
    """Recognize HTTP URLs whose split round trip cannot change them."""
    if type(url) is not str or not url.isascii():
        return False

    if url.startswith("https://"):
        authority_start = len("https://")
    elif url.startswith("http://"):
        authority_start = len("http://")
    else:
        return False

    return (
        len(url) > authority_start
        and url[authority_start] not in "/?#"
        and "[" not in url
        and "]" not in url
        and "\t" not in url
        and "\r" not in url
        and "\n" not in url
        and not url.endswith(("?", "#"))
        and "?#" not in url
    )


def resolve_file_url(raw_url: str, base_url: str) -> str | None:
    """Return the entry's absolute URL, or None when it is not usable.

    PEP 691 allows a relative ``url``, which resolves against the package
    page.  ``urlsplit`` rejects a netloc it cannot parse, such as an
    unbalanced bracket in an IPv6 host, and ``encode`` rejects a string
    with no UTF-8 form, such as one holding an unpaired surrogate; both
    signal it with a ``ValueError``.

    ``urlsplit`` deletes a tab, CR or LF anywhere in a URL, so the split
    round trip stores the URL a later parse of the record would yield.
    """
    if _normalized_ascii_http_url(raw_url):
        return raw_url

    try:
        # urljoin resolves a same-scheme URL against the base, which would
        # hand ``https:///pkg.whl`` the base's authority.
        absolute = (
            raw_url
            if raw_url.startswith(("https://", "http://"))
            else join_url(base_url, raw_url)
        )
        file_url = normalize_url(absolute)

        # Encode only to reject a string with no UTF-8 form.
        file_url.encode()
    except ValueError:
        return None

    return file_url
