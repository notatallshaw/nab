"""Local conversion imports the engine's boundary checker can inspect."""


def _direct() -> str:
    from nab_markersets.conversions import MarkerSetCache

    return MarkerSetCache.__name__


def _dotted() -> str:
    import nab_markersets.conversions as conversions

    return conversions.MarkerSetCache.__name__


def _through_package() -> str:
    from nab_markersets import conversions

    return conversions.MarkerSetCache.__name__


def _algebra_module() -> str:
    from nab_markersets._algebra import formula

    return formula.Atom.__name__


def _algebra_symbol() -> str:
    from nab_markersets._algebra.formula import Atom

    return Atom.__name__


def _dispatch_direct() -> str:
    return _direct()


def _unused() -> str:
    return ""
