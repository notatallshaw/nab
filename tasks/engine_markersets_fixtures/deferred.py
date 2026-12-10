"""Local conversion imports the engine's boundary checker can inspect."""


def _direct() -> str:
    from nab_markersets.conversions import MarkerSetCache  # noqa: PLC0415 - test a deferred import

    return MarkerSetCache.__name__


def _dotted() -> str:
    import nab_markersets.conversions as conversions  # noqa: PLC0415, PLR0402 - test a deferred dotted import

    return conversions.MarkerSetCache.__name__


def _through_package() -> str:
    from nab_markersets import conversions  # noqa: PLC0415 - test a deferred import

    return conversions.MarkerSetCache.__name__


def _algebra_module() -> str:
    from nab_markersets._algebra import formula  # noqa: PLC0415 - test a deferred import

    return formula.Atom.__name__


def _algebra_symbol() -> str:
    from nab_markersets._algebra.formula import Atom  # noqa: PLC0415 - test a deferred import

    return Atom.__name__


def _dispatch_direct() -> str:
    return _direct()


def _unused() -> str:
    return ""
