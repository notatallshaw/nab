"""Top-level conversion imports the engine's boundary checker can inspect."""

from nab_markersets import conversions
from nab_markersets.conversions import MarkerSetCache


def direct_import() -> str:
    """Refer to a class imported from the conversion module."""
    return MarkerSetCache.__name__


def package_import() -> str:
    """Reach the conversion module through its parent package."""
    return conversions.MarkerSetCache.__name__


def no_markers() -> str:
    """Provide an entry point with no reference to the marker algebra."""
    return ""
