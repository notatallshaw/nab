"""Verify the wheels installed by a native lockfile consumer."""

from __future__ import annotations

import sys
from importlib import import_module
from importlib.metadata import distributions, version


def _check_versions(arguments: list[str]) -> None:
    for package, expected in zip(arguments[::2], arguments[1::2], strict=True):
        assert version(package) == expected
        assert getattr(import_module(package), "__version__", None) == expected


def main(check: str, arguments: list[str]) -> None:
    """Check imports, versions or the complete set of installed distributions."""
    if check == "versions":
        _check_versions(arguments)
        return

    installed = {dist.name for dist in distributions()}
    if check == "exact":
        assert installed == set(arguments)
    elif check == "without-member":
        assert version("nativeleaf") == "1"
        assert "member" not in installed
    else:
        msg = f"unknown installation check {check!r}"
        raise SystemExit(msg)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
