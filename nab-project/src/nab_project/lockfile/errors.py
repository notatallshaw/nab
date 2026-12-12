"""Errors shared by lockfile assembly and writers."""


class MissingHashError(ValueError):
    """A selected artifact has no usable hash for the requested format."""


class MissingSdistError(ValueError):
    """A release selected under the sdist-only policy has no source archive.

    The resolver may read metadata from a wheel for that release. The lock
    still needs an sdist it can pin.
    """


class MissingVcsCommitError(ValueError):
    """A VCS pin lacks the immutable commit identifier required by PEP 751."""


class LockValidationError(ValueError):
    """A lock writer rejected the document it was about to emit."""


class UnsoundSimplificationError(ValueError):
    """A serialized marker changes the environments that install a package."""


class DivergentBaseDependencyError(ValueError):
    """Conflict forks in one environment pin a base dependency differently."""
