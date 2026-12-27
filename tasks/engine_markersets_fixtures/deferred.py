"""Local conversion imports the engine's boundary checker can inspect."""


def direct_import() -> str:
    """Refer to a class imported from the conversion module."""
    from nab_markersets.conversions import MarkerSetCache

    return MarkerSetCache.__name__


def module_alias() -> str:
    """Reach the conversion module through a local alias."""
    import nab_markersets.conversions as marker_conversions

    return marker_conversions.MarkerSetCache.__name__


def package_import() -> str:
    """Reach the conversion module through its parent package."""
    from nab_markersets import conversions

    return conversions.MarkerSetCache.__name__


def algebra_module() -> str:
    """Import an internal algebra module."""
    from nab_markersets._algebra import formula

    return formula.Atom.__name__


def algebra_symbol() -> str:
    """Refer to a class inside an internal algebra module."""
    from nab_markersets._algebra.formula import Atom

    return Atom.__name__


def call_helper() -> str:
    """Reach an import through another function in this module."""
    return direct_import()


def no_markers() -> str:
    """Provide an entry point with no reference to the marker algebra."""
    return ""
