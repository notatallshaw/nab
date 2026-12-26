"""Measure one live resolution, including any retry for a yanked file."""

from __future__ import annotations

from functools import partial
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple

from packaging.ranges import VersionRange

from nab_index.http.httpx import HttpxAsyncTransport
from nab_project.fetch.coordinator import FetchCoordinator
from nab_project.fetch.indexes import index_routes
from nab_provider.errors import MissingExtraError, YankAdmissionRequiredError
from nab_provider.provider import split_extra
from nab_resolver.errors import ResolutionError
from nab_resolver.resolver import Resolver

from .config import (
    YankStats,
    build_benchmark_provider,
    build_benchmark_resolver_inputs,
    retry_yanked_resolution,
)
from .host import BenchmarkTimeout
from .source import BENCHMARKS_DIR

if TYPE_CHECKING:
    from collections.abc import Iterator

    from packaging.version import Version

    from nab_project.inputs import ResolveInputs
    from nab_provider.stats import ProviderStats
    from nab_provider.targets.model import ResolveTarget
    from nab_resolver.resolver import ResolverStats

    from .config import BenchmarkRequirements
    from .host import BenchmarkHost


CACHE_DIR = BENCHMARKS_DIR / "cache"


class Observation(NamedTuple):
    """Choices, a possible failure, and work done by a single measured run."""

    choices: dict[str, Version]
    error: str | None
    search: ResolverStats[str]
    provider: ProviderStats
    yanked_proxy_rounds: int
    wall_time_seconds: float

    def packages(self) -> Iterator[tuple[str, Version]]:
        """Exclude extra proxy keys from both the pins and the package count."""
        for package, version in self.choices.items():
            if split_extra(package)[1] is None:
                yield package, version


def solve(
    requirements: BenchmarkRequirements,
    constraints: BenchmarkRequirements | None,
    config: ResolveInputs,
    target: ResolveTarget,
    host: BenchmarkHost,
) -> Observation:
    """Measure resolution and any retry with a single coordinator and timeout."""
    inputs = build_benchmark_resolver_inputs(requirements, constraints)
    with FetchCoordinator(
        HttpxAsyncTransport(),
        indexes=list(config.indexes),
        cache_dir=CACHE_DIR,
        index_routes=index_routes(config),
    ) as coordinator:
        make_provider = partial(
            build_benchmark_provider,
            coordinator,
            config=config,
            target=target,
            inputs=inputs,
        )
        provider = make_provider()
        resolver = Resolver(
            provider,
            range_type=VersionRange,
            root_version="0",
            format_range=provider.format_range,
        )
        retry = YankStats()

        choices: dict[str, Version]
        error: str | None = None

        # Setup and report formatting are outside the measured interval.
        start = monotonic()
        try:
            with host.wall_timeout():
                try:
                    choices = resolver.resolve(
                        inputs.requirements, constraints=inputs.constraints
                    )
                except (
                    ResolutionError,
                    MissingExtraError,
                    YankAdmissionRequiredError,
                ) as exc:
                    choices, provider = retry_yanked_resolution(
                        provider, resolver, make_provider, inputs, exc, retry
                    )
        except (BenchmarkTimeout, Exception) as exc:
            elapsed = monotonic() - start
            choices = {}
            error = f"{type(exc).__name__}: {exc}"
        else:
            elapsed = monotonic() - start

        return Observation(
            choices,
            error,
            resolver.stats,
            provider.stats,
            retry.rounds,
            round(elapsed, 3),
        )
