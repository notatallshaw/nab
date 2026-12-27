"""Portable run labels and filename components for benchmark reports."""

import argparse
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

_LEGACY_STRATEGY_SUFFIXES = ("-lowest-direct", "-lowest")
_PORTABLE_COMPONENT_START = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)
_PORTABLE_COMPONENT_CHARS = _PORTABLE_COMPONENT_START | frozenset(".-")
_MAX_PORTABLE_COMPONENT_LENGTH = 128
_WINDOWS_RESERVED_COMPONENTS = frozenset(
    {
        "aux",
        "con",
        "nul",
        "prn",
        *(f"com{number}" for number in range(1, 10)),
        *(f"lpt{number}" for number in range(1, 10)),
    }
)


def is_portable_path_component(
    value: str,
    *,
    max_length: int = _MAX_PORTABLE_COMPONENT_LENGTH,
) -> bool:
    """Return whether *value* is a portable single filename component."""
    if (
        not value
        or len(value) > max_length
        or value[0] not in _PORTABLE_COMPONENT_START
        or value.endswith(".")
        or any(char not in _PORTABLE_COMPONENT_CHARS for char in value)
    ):
        return False
    windows_basename = value.partition(".")[0].casefold()
    return windows_basename not in _WINDOWS_RESERVED_COMPONENTS


def result_directory_label(value: str) -> str:
    """Validate a user-provided results-directory label."""
    if not is_portable_path_component(value):
        msg = f"result label must use a portable ASCII filename, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    return value


def duplicates(names: Iterable[str]) -> list[str]:
    """Return repeated names once each, in the order used for diagnostics."""
    return sorted(name for name, count in Counter(names).items() if count > 1)


def legacy_strategy(stem: str) -> tuple[str, str] | None:
    """Split a retired file stem into its canonical stem and resolution policy."""
    for suffix in _LEGACY_STRATEGY_SUFFIXES:
        if stem.casefold().endswith(suffix):
            return stem[: -len(suffix)], suffix.removeprefix("-")
    return None


def split_selector(spec: str) -> tuple[str, str] | None:
    """Separate a file stem from a scenario name, preserving bare selectors."""
    stem, separator, name = spec.partition(":")
    if not separator:
        return None

    # A Windows drive letter and its separator do not identify a scenario file.
    if len(stem) == 1 and stem.isalpha() and name.startswith(("/", "\\")):
        msg = f"scenario file stem must use a portable ASCII filename, got {spec!r}"
        raise ValueError(msg)

    return stem, name


def scenario_file(directory: Path, stem: str) -> Path:
    """Locate a scenario file below its configured directory."""
    if not is_portable_path_component(stem):
        msg = f"scenario file stem must use a portable ASCII filename, got {stem!r}"
        raise ValueError(msg)

    path = (directory / f"{stem}.toml").resolve()
    if not path.is_relative_to(directory.resolve()):
        msg = f"scenario file {stem!r} resolves outside SCENARIOS_DIR"
        raise ValueError(msg)

    return path


def standard_files_in(directory: Path) -> list[Path]:
    """List the same single-environment inputs for every benchmark runner."""
    standard_files = sorted(
        path
        for path in directory.iterdir()
        if path.name.endswith(".toml")
        and not path.stem.casefold().startswith("universal")
    )
    clones = [
        path.name for path in standard_files if legacy_strategy(path.stem) is not None
    ]
    if clones:
        msg = "legacy strategy-clone scenario files are not supported: " + ", ".join(
            clones
        )
        raise ValueError(msg)

    collisions = duplicates(path.stem.casefold() for path in standard_files)
    if collisions:
        msg = (
            "scenario file stems collide on case-insensitive filesystems: "
            + ", ".join(collisions)
        )
        raise ValueError(msg)

    return standard_files
