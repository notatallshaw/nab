"""Provider failures and the index errors a fetch port may report."""

from __future__ import annotations

from typing import TYPE_CHECKING

from nab_index.errors import (
    HttpError,
    IndexAccessError,
    MalformedSimpleResponseError,
    MetadataHashMismatchError,
    SdistHashMismatchError,
    UnserveableUrlError,
    UnsupportedWheelError,
    WheelHashMismatchError,
)

if TYPE_CHECKING:
    from packaging.version import Version

__all__ = [
    "ConfigError",
    "ForeignMetadataError",
    "HttpError",
    "IncompatiblePythonError",
    "IndexAccessError",
    "InvalidUploadTimeError",
    "MalformedSimpleResponseError",
    "MetadataError",
    "MetadataHashMismatchError",
    "MissingExtraError",
    "OverrideConflictError",
    "SdistHashMismatchError",
    "SiblingMetadataDivergenceError",
    "SourceBuildPolicyError",
    "SourceNameMismatchError",
    "UnserveableUrlError",
    "UnsupportedSdistError",
    "UnsupportedWheelError",
    "WheelHashMismatchError",
    "YankAdmissionRequiredError",
]


class ConfigError(ValueError):
    """Raised when ``[tool.nab]`` configuration is invalid."""


class OverrideConflictError(ConfigError):
    """A per-package and a per-index override set the same field for one candidate.

    Raised at resolve time, since it depends on the candidate's version and on
    the index serving it.  The two surfaces are not ranked, so an overlap is an
    error rather than a precedence call.
    """


class MissingExtraError(Exception):
    """Raised when a user-requested extra is not provided by the package."""


class MetadataError(Exception):
    """Raised when dependency metadata cannot be extracted.

    ``_look_ahead_ok`` treats it as a rejection and moves to the next version,
    so anything that has to end the resolve must not subclass it.

    ``filtered_sdist_version`` marks the one failure the report can say more
    about than the message does: the metadata ladder wanted an sdist the
    listing filter had removed.  Naming the rung that removed it means
    walking the listing, so the marker travels instead and the report walks
    only if the resolve goes on to fail.
    """

    filtered_sdist_version: Version | None = None


class UnsupportedSdistError(MetadataError):
    """An sdist or source tree yielded no dependency metadata.

    Raised for a build the effective :class:`BuildPolicy` refuses, and for any
    other failure to get metadata out of the artifact or tree.
    """


class SourceBuildPolicyError(UnsupportedSdistError):
    """A declared source needs a backend run the effective policy refuses.

    Its own class because the decision is split across the fetch port: the
    provider resolves the policy, the host finds the static read empty.
    """


class ForeignMetadataError(MetadataError):
    """An index candidate's METADATA names another project or version.

    ``Name`` and ``Version`` say which release an artifact is, so the
    dependency list beside them is that other release's.
    """


class IncompatiblePythonError(MetadataError):
    """A candidate's effective Requires-Python excludes the resolve target."""


class InvalidUploadTimeError(Exception):
    """Raised when an index upload-time is not the timezone-aware UTC PEP 700 needs."""


class SiblingMetadataDivergenceError(Exception):
    """Raised when a version's tie-ranked wheels declare different target deps.

    nab reads one wheel's dependencies per version, so a tie whose wheels
    disagree is an ambiguity: pinning from one silently contradicts an install
    of the other.
    """


class SourceNameMismatchError(Exception):
    """Raised when a materialised source's project name differs from its declaration.

    A declared source is the only candidate for the package it names, so a tree
    whose project name does not canonicalise to that name would pin another
    distribution.
    """


class YankAdmissionRequiredError(Exception):
    """A candidate needs an admission proof before its metadata can be used."""

    def __init__(self, package: str, version: Version) -> None:
        """Identify the candidate whose preparation must wait."""
        super().__init__(f"{package}=={version} requires yanked-file admission")
        self.package = package
        self.version = version
