"""Top-level conversion imports the engine's boundary checker can inspect."""

from nab_markersets import conversions
from nab_markersets.conversions import MarkerSetCache


def _direct() -> str:
    return MarkerSetCache.__name__


def _through_package() -> str:
    return conversions.MarkerSetCache.__name__


def _unused() -> str:
    return ""
