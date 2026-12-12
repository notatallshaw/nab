"""Failures reported by index clients, transports and artifact readers."""

from ._compat import override


class IndexAccessError(Exception):
    """An index could not produce a usable answer.

    A remote index fails with :class:`HttpError`, a ``file://`` index with
    :class:`~nab_index.simple.local.LocalIndexError`.
    """


class HttpError(IndexAccessError):
    """A request failed, or answered with a status the caller cannot use."""


class UnserveableUrlError(HttpError):
    """The index will not serve this URL, and asking again gets the same answer.

    Examples include a 404 on an advertised PEP 658 sidecar, a 403 and a 410.
    Transient failures such as a 408 or 429, exhausted server retries and failed
    connections remain :class:`HttpError`.
    """


class MalformedSimpleResponseError(HttpError):
    """The index served a 200 response that is not a usable Simple-API body.

    Covers a listing body that neither the JSON nor the HTML decoder will
    take, and a PEP 658 metadata sidecar that is not valid UTF-8.
    """


class SerializationMismatchError(MalformedSimpleResponseError):
    """A Simple API response conflicts with the configured format."""

    def __init__(self, message: str, suggestion: str) -> None:
        """Keep corrective advice available to callers that group diagnostics."""
        super().__init__(message, suggestion)
        self.message = message
        self.suggestion = suggestion

    @override
    def __str__(self) -> str:
        """Include the correction for standalone callers."""
        return f"{self.message}\n    try: {self.suggestion}"


class MetadataHashMismatchError(Exception):
    """Fetched PEP 658 metadata did not match its published hash."""


class SdistHashMismatchError(Exception):
    """A fetched sdist archive did not match its published hash."""


class WheelHashMismatchError(Exception):
    """A range-recovered wheel's bytes did not match its published hash."""


class UnsupportedWheelError(Exception):
    """A wheel's ``.dist-info`` contradicts its own filename.

    Raised when a wheel carries more than one top-level ``.dist-info``
    directory, or a single one whose name does not canonicalise to the
    distribution named by the wheel's filename.
    """
