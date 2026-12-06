"""Root package sentinel for the virtual root.

Lives in its own module so the resolver phase modules can share
the sentinel without importing from ``resolver.py`` at module load
time (which would create a cycle).
"""

from __future__ import annotations

from typing import Final

from ._compat import override

__all__ = [
    "ROOT",
    "RootPackage",
]


class RootPackage:
    """Singleton sentinel for the virtual root package.

    Uses object identity so it can never collide with user package names.
    The resolver's package-keyed dicts hash it on every lookup, so it
    defines no ``__hash__`` of its own and hashes through ``object``
    without a Python frame.
    """

    @override
    def __reduce__(self) -> str | tuple[object, ...]:
        """Restore the virtual root by name so copies preserve its identity."""
        if self is ROOT:
            return "ROOT"
        return super().__reduce__()

    @override
    def __repr__(self) -> str:
        """Label the virtual root in diagnostic output."""
        return "<root>"


ROOT: Final[object] = RootPackage()
