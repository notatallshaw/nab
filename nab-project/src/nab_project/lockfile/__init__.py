"""Build, read and validate project lockfiles."""

from __future__ import annotations

import warnings
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .model import TargetLock as TargetLock
else:

    def __getattr__(name: str) -> object:
        # Importing a lockfile submodule must not load the model or warn.
        if name != "TargetLock":
            msg = f"module {__name__!r} has no attribute {name!r}"
            raise AttributeError(msg)

        from .model import TargetLock  # noqa: PLC0415

        warnings.warn(
            "nab_project.lockfile.TargetLock is deprecated. "
            "Import TargetLock from nab_project.lockfile.model instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        # A from-import checks the package before fetching the attribute.
        # Publish the alias after the warning so the second lookup is silent.
        globals()[name] = TargetLock
        return TargetLock
