"""Build and evaluate a marker environment for one resolution target."""

from __future__ import annotations

__lazy_modules__ = ("nab_markersets.marker_syntax",)

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from packaging.markers import (
    UndefinedComparison,
    UndefinedEnvironmentName,
    default_environment,
)

from nab_markersets.marker_syntax import extra_equality_name

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet

    from packaging.markers import Environment, Marker

__all__ = [
    "EnvironmentSource",
    "UnevaluableMarkerError",
    "classify_dependency",
    "evaluate_prepared",
    "host_environment",
    "marker_environment",
    "marker_evaluation_error",
]

EnvironmentSource = Callable[[], Mapping[str, object]]


class UnevaluableMarkerError(ValueError):
    """A dependency marker parses but its environment or operator cannot decide it."""


def marker_evaluation_error(
    marker: Marker, exc: UndefinedComparison | UndefinedEnvironmentName
) -> UnevaluableMarkerError:
    """Return an evaluation error naming the complete dependency marker."""
    return UnevaluableMarkerError(f"marker {marker} cannot be evaluated: {exc}")


def evaluate_prepared(
    marker: Marker, environment: dict[str, str | AbstractSet[str]]
) -> bool:
    """Evaluate a prepared marker environment, naming the marker if evaluation fails."""
    try:
        return marker.evaluate_prepared(environment)
    except (UndefinedComparison, UndefinedEnvironmentName) as exc:
        raise marker_evaluation_error(marker, exc) from exc


def host_environment(
    env_source: EnvironmentSource = default_environment,
) -> dict[str, str]:
    """Return the host's PEP 508 environment, keeping only string-valued entries."""
    env = {key: value for key, value in env_source().items() if isinstance(value, str)}
    # Legacy CPython source builds report an empty local version segment.
    if env.get("python_full_version", "").endswith("+"):
        env["python_full_version"] += "local"
    return env


def classify_dependency(
    marker: Marker | None,
    environment: dict[str, str | AbstractSet[str]],
    normalized_extras: AbstractSet[str],
) -> set[str] | None:
    """Classify a dependency against a prepared provider environment.

    An empty set means a base dependency, and None means inactive. Otherwise
    return the extras that activate the dependency individually.
    """
    if marker is None or evaluate_prepared(marker, environment):
        return set()
    if not normalized_extras:
        return None

    # A single equality can match only the named extra, in either operand order.
    name = extra_equality_name(marker)
    if name is not None:
        return {name} if name in normalized_extras else None
    if "extra" not in str(marker):
        return None

    env = dict(environment)
    matched: set[str] = set()
    for extra in normalized_extras:
        env["extra"] = extra
        if evaluate_prepared(marker, env):
            matched.add(extra)
    return matched or None


def marker_environment(environment: Mapping[str, str]) -> Environment:
    """Copy a complete marker mapping into the standard environment type."""
    return {
        "implementation_name": environment["implementation_name"],
        "implementation_version": environment["implementation_version"],
        "os_name": environment["os_name"],
        "platform_machine": environment["platform_machine"],
        "platform_release": environment["platform_release"],
        "platform_system": environment["platform_system"],
        "platform_version": environment["platform_version"],
        "platform_python_implementation": environment["platform_python_implementation"],
        "python_full_version": environment["python_full_version"],
        "python_version": environment["python_version"],
        "sys_platform": environment["sys_platform"],
    }
