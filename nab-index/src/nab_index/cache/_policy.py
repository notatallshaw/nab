"""Freshness and source-response identity for cached Simple API entries."""

from __future__ import annotations

__lazy_modules__ = ("json", "nab_index._json_decode", "nab_provider.digest", "time")

import json
import time
from typing import TYPE_CHECKING, Final, final

from nab_provider.digest import is_hex_digest

from .._compat import override
from .._json_decode import decode_json

if TYPE_CHECKING:
    from nab_provider.index.json_values import JsonValue


@final
class CachePolicy:
    """RFC 9111-style freshness policy for one Simple API entry.

    ``fetched_at`` is the start of the freshness window: when nab received the
    response, less any Age a relaying shared cache reported.

    ``etag`` is the entity tag to revalidate with. A tag nab cannot send back
    in a request header is dropped.

    ``page_url`` is the URL the stored body was retrieved from, the base its
    relative entries resolve against. It is ``None`` for the negative
    sentinel, which has no body, and for an entry cached without it.

    ``body_digest`` is the sha256 hex of the raw body this policy governs, and
    binds a parsed-listing blob to that body. It is ``None`` for an older
    policy or a bodyless negative entry. A stored value that is not 64 hex
    characters is dropped.
    """

    __slots__ = ("body_digest", "etag", "fetched_at", "max_age", "page_url")

    fetched_at: Final[int]
    max_age: Final[int]
    etag: Final[str | None]
    page_url: Final[str | None]
    body_digest: Final[str | None]

    def __init__(
        self,
        fetched_at: int,
        max_age: int,
        etag: str | None,
        page_url: str | None = None,
        body_digest: str | None = None,
    ) -> None:
        """Retain the freshness inputs and representation identity for one entry."""
        self.fetched_at = fetched_at
        self.max_age = max_age
        self.etag = etag
        self.page_url = page_url
        self.body_digest = body_digest

    def _key(self) -> tuple[int, int, str | None, str | None, str | None]:
        """Return the freshness fields used in comparisons and hashes."""
        return self.fetched_at, self.max_age, self.etag, self.page_url, self.body_digest

    @override
    def __eq__(self, other: object) -> bool:
        """Compare policies by their freshness inputs and representation."""
        if type(other) is not CachePolicy:
            return NotImplemented

        return self._key() == other._key()

    @override
    def __hash__(self) -> int:
        """Hash the same fields used in comparisons."""
        return hash(self._key())

    def with_body_digest(self, digest: str | None) -> CachePolicy:
        """Bind this freshness policy to the stored response body."""
        return CachePolicy(
            self.fetched_at, self.max_age, self.etag, self.page_url, digest
        )

    def is_fresh(self, now: int | None = None) -> bool:
        """Return True if the entry is still within its freshness window."""
        current = int(time.time()) if now is None else now
        # A clock adjustment can put a persisted fetch time in the future.
        return 0 <= current - self.fetched_at < self.max_age


def encode_policy(policy: CachePolicy) -> bytes:
    doc: dict[str, JsonValue] = {
        "fetched_at": policy.fetched_at,
        "max_age": policy.max_age,
        "etag": _policy_etag(policy.etag),
        "page_url": policy.page_url,
    }
    # Emit only when set so an older policy or a bodyless negative entry keeps
    # its previous form; absence decodes back to None.
    if policy.body_digest is not None:
        doc["body_digest"] = policy.body_digest
    return json.dumps(doc).encode("utf-8")


def _policy_page_url(value: JsonValue) -> str | None:
    """Page URL from a decoded policy, or None when it is unusable as a base."""
    return value if isinstance(value, str) and value else None


def is_sendable_etag(value: str) -> bool:
    """Whether an entity tag can go back out in a request header.

    Only printable ASCII passes. RFC 9110 8.8.3 admits obs-text in an
    entity-tag, and httpx raises on a non-ASCII request header value; a tag
    read out of a line-folded field carries the fold's CR and LF, which
    RFC 9112 5.2 forbids a sender to generate.
    """
    return value.isascii() and value.isprintable()


def _policy_etag(value: JsonValue) -> str | None:
    """Entity tag from a policy, or None when it cannot be sent back."""
    return value if isinstance(value, str) and is_sendable_etag(value) else None


def decode_policy(policy_bytes: bytes) -> CachePolicy | None:
    """Decode stored policy bytes, or ``None`` when they are not a policy.

    ``json`` can decode values such as ``1e400`` to infinity. Converting that
    value with ``int()`` raises :class:`OverflowError`.
    """
    try:
        doc = decode_json(policy_bytes)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None

    fetched_at = doc.get("fetched_at")
    max_age = doc.get("max_age")
    if not isinstance(fetched_at, (int, float, str)) or not isinstance(
        max_age, (int, float, str)
    ):
        return None

    try:
        start, lifetime = int(fetched_at), int(max_age)
    except (ValueError, OverflowError):
        return None
    return CachePolicy(
        fetched_at=start,
        max_age=lifetime,
        etag=_policy_etag(doc.get("etag")),
        page_url=_policy_page_url(doc.get("page_url")),
        body_digest=parse_body_digest(doc.get("body_digest")),
    )


_SHA256_HEX_LEN = 64


def parse_body_digest(value: JsonValue) -> str | None:
    """Return a stored Simple API response's SHA-256 digest when it is valid."""
    if (
        isinstance(value, str)
        and len(value) == _SHA256_HEX_LEN
        and is_hex_digest(value)
    ):
        return value

    return None
