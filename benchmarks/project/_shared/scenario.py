"""Prepare one live benchmark for the standard, canary and profiling runners."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple

from packaging.version import InvalidVersion

from nab_markersets.python_versions import validate_python_version
from nab_provider.provider import ResolutionStrategy

from .config import (
    build_benchmark_config,
    expand_project_extras,
    parse_requirements,
    parse_scenario_build_packages,
    parse_scenario_index_routes,
    parse_scenario_indexes,
    parse_scenario_project_metadata,
    parse_scenario_requirement_strings,
    parse_scenario_vcs_config,
    parse_trust_unverified_sdist_deps,
    parse_unsupported_reason,
    validate_scenario_build_policy,
    validate_scenario_settings,
)
from .datetime import parse_datetime
from .host import (
    BenchmarkHost,
    parse_requires_matching_host,
    parse_target_marker_environment,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from typing_extensions import TypedDict

    from nab_project.inputs import ResolveInputs
    from nab_provider.index.config import IndexConfig
    from nab_provider.provider import BuildPolicy
    from nab_provider.sources.vcs_admission import VcsConfig
    from nab_provider.targets.model import ResolveTarget

    from .config import (
        BenchmarkRequirements,
        ScenarioProjectMetadata,
        ScenarioRequirementStrings,
    )

    class PreparedRun(TypedDict, closed=True):
        """Arguments for a single solve after admitting its host."""

        requirements: BenchmarkRequirements
        constraints: BenchmarkRequirements | None
        config: ResolveInputs
        target: ResolveTarget
        host: BenchmarkHost


def scenario_python(name: str, scenario: Mapping[str, object]) -> str:
    """Read a target version before constructing its marker environment."""
    python = scenario.get("python_version")
    if not isinstance(python, str) or not python:
        msg = f"{name}: python_version must be a non-empty string"
        raise ValueError(msg)

    try:
        validate_python_version(python)
    except InvalidVersion as exc:
        msg = f"{name}: invalid python_version {python!r}"
        raise ValueError(msg) from exc

    return python


def scenario_cutoff(
    name: str, scenario: Mapping[str, object]
) -> tuple[str | None, datetime | None]:
    """Keep the declared timestamp and the cutoff it gives the solver."""
    cutoff = scenario.get("datetime")
    if cutoff is None:
        return None, None
    if not isinstance(cutoff, str) or not cutoff:
        msg = f"{name}: datetime must be a non-empty string"
        raise ValueError(msg)

    try:
        return cutoff, parse_datetime(cutoff)
    except ValueError as exc:
        msg = f"{name}: invalid datetime {cutoff!r}"
        raise ValueError(msg) from exc


def scenario_resolution(
    scenario: Mapping[str, object],
    *,
    scenario_name: str,
    override: ResolutionStrategy | None = None,
) -> ResolutionStrategy:
    """Return a validated scenario strategy, optionally overridden explicitly."""
    resolution_raw = scenario.get("resolution", ResolutionStrategy.HIGHEST.value)
    try:
        declared = ResolutionStrategy(resolution_raw)
    except (TypeError, ValueError) as exc:
        valid = sorted(strategy.value for strategy in ResolutionStrategy)
        msg = (
            f"{scenario_name}: resolution must be one of {valid!r},"
            f" got {resolution_raw!r}"
        )
        raise ValueError(msg) from exc
    return override or declared


class ScenarioSettings(NamedTuple):
    """Validated settings before applying a host or strategy override."""

    roots: ScenarioRequirementStrings
    project: ScenarioProjectMetadata
    markers: dict[str, str]
    indexes: list[IndexConfig]
    routes: dict[str, str]
    builds: dict[str, BuildPolicy]
    vcs: VcsConfig
    trust_unverified_sdist_deps: bool
    cutoff: str | None
    uploaded_prior_to: datetime | None

    def requirements_for(self, target: ResolveTarget) -> list[str]:
        """Expand project extras using this target's environment."""
        requirements = self.roots.requirements.copy()
        if self.project.project_name:
            requirements.extend(
                expand_project_extras(
                    self.project.project_name,
                    self.project.project_extras,
                    self.project.optional_dependencies,
                    marker_environment=target.marker_env,
                )
            )
        return requirements

    def config(self, resolution: ResolutionStrategy) -> ResolveInputs:
        """Apply the selected policy without changing the scenario definition."""
        return build_benchmark_config(
            uploaded_prior_to=self.uploaded_prior_to,
            indexes=self.indexes,
            index_routes=self.routes,
            build_policy_overrides=self.builds,
            resolution=resolution,
            trust_unverified_sdist_deps=self.trust_unverified_sdist_deps,
            vcs=self.vcs,
        )


def parse_settings(name: str, scenario: Mapping[str, object]) -> ScenarioSettings:
    """Validate the scenario fields in the same order for all three runners."""
    validate_scenario_settings(name, scenario)
    trust = parse_trust_unverified_sdist_deps(name, scenario)
    roots = parse_scenario_requirement_strings(name, scenario)
    vcs = parse_scenario_vcs_config(name, scenario)
    project = parse_scenario_project_metadata(name, scenario)
    indexes = parse_scenario_indexes(name, scenario)
    routes = parse_scenario_index_routes(name, scenario, indexes)
    markers = parse_target_marker_environment(name, scenario)
    builds = parse_scenario_build_packages(name, scenario)
    if parse_unsupported_reason(name, scenario) is None:
        validate_scenario_build_policy(name, markers, builds)

    cutoff, uploaded_prior_to = scenario_cutoff(name, scenario)
    return ScenarioSettings(
        roots=roots,
        project=project,
        markers=markers,
        indexes=indexes,
        routes=routes,
        builds=builds,
        vcs=vcs,
        trust_unverified_sdist_deps=trust,
        cutoff=cutoff,
        uploaded_prior_to=uploaded_prior_to,
    )


def prepare_run(
    requirements: list[str],
    constraints: list[str],
    config: ResolveInputs,
    target: ResolveTarget,
    host: BenchmarkHost,
) -> PreparedRun:
    """Parse root and constraint markers against the same admitted target."""
    env = target.marker_env
    return {
        "requirements": parse_requirements(
            requirements, vcs_config=config.vcs, marker_environment=env
        ),
        "constraints": parse_requirements(
            constraints, vcs_config=config.vcs, marker_environment=env
        )
        if constraints
        else None,
        "config": config,
        "target": target,
        "host": host,
    }


def prepare_for_host(
    name: str,
    scenario: Mapping[str, object],
    resolution_override: ResolutionStrategy | None,
    host: BenchmarkHost | None,
    timeout: int,
) -> PreparedRun | str:
    """Prepare a canary or profile run, or explain why the host cannot run it."""
    settings = parse_settings(name, scenario)
    resolution = scenario_resolution(
        scenario, scenario_name=name, override=resolution_override
    )
    requires_host = parse_requires_matching_host(name, scenario, settings.markers)

    python = scenario_python(name, scenario)
    effective_host = host or BenchmarkHost.current(timeout)
    admission = effective_host.target_for(
        python, settings.markers, requires_matching_host=requires_host
    )
    if admission.target is None:
        return admission.inapplicable_reason

    return prepare_run(
        settings.requirements_for(admission.target),
        settings.roots.constraints,
        settings.config(resolution),
        admission.target,
        effective_host,
    )
