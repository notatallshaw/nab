"""Errors shared by the declaration readers and their callers."""


class ScriptMetadataError(ValueError):
    """A script has no usable PEP 723 metadata."""


class InputChangedError(ValueError):
    """A prepared project's declarations changed during the operation."""
