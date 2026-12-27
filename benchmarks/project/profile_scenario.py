r"""Single-scenario profiling runner.

Usage:
    # sampling profiler (requires .venv-3.15)
    .venv-3.15/bin/python -m profiling.sampling run -r 5khz --flamegraph \
        -o profile.html -m benchmarks.project.profile_scenario <scenario>

    # cProfile (any venv)
    python -m benchmarks.project.profile_scenario <scenario> --cprofile

<scenario> is a bare name (first TOML match wins) or ``toml_stem:name``,
e.g. ``pip:cburroughs-v3 --resolution lowest``.
"""

from __future__ import annotations

import argparse
import cProfile
import pstats
from typing import TYPE_CHECKING

from nab_project.toml_io import load_path, require_table
from nab_provider.provider import ResolutionStrategy

from . import scenarios as sc
from ._shared.config import parse_unsupported_reason, validate_scenario_settings
from ._shared.scenario import prepare_for_host

if TYPE_CHECKING:
    from collections.abc import Mapping

    from ._shared.host import BenchmarkHost
    from ._shared.scenario import PreparedRun
    from ._shared.standard_result import StandardRun


def find_scenario(spec: str) -> tuple[str, dict[str, object]]:
    if ":" in spec:
        toml_stem, name = spec.split(":", 1)
        for suffix, resolution in (
            ("-lowest-direct", "lowest-direct"),
            ("-lowest", "lowest"),
        ):
            if toml_stem.endswith(suffix):
                canonical = toml_stem.removesuffix(suffix)
                msg = (
                    f"strategy-clone selector {spec!r} was retired; use "
                    f"{canonical}:{name} --resolution {resolution}"
                )
                raise SystemExit(msg)

        toml_path = sc.SCENARIOS_DIR / f"{toml_stem}.toml"
        try:
            data = load_path(toml_path)
        except FileNotFoundError as exc:
            msg = f"no TOML file for stem {toml_stem!r}"
            raise SystemExit(msg) from exc

        if name not in data:
            msg = f"scenario {name!r} not found in {toml_stem}.toml"
            raise SystemExit(msg)

        return name, require_table(data[name], spec)

    for path in sc.standard_scenario_files():
        data = load_path(path)
        if spec in data:
            return spec, require_table(data[spec], f"{path.stem}:{spec}")

    msg = f"scenario {spec!r} not found"
    raise SystemExit(msg)


def build_inputs(
    name: str,
    scenario: Mapping[str, object],
    resolution_override: ResolutionStrategy | None = None,
    host: BenchmarkHost | None = None,
) -> PreparedRun:
    """Select the target and inputs for one supported scenario."""
    if "unsupported_reason" in scenario:
        validate_scenario_settings(name, scenario)
        reason = parse_unsupported_reason(name, scenario)
        msg = f"{name}: cannot profile this scenario: {reason}"
        raise SystemExit(msg)

    prepared = prepare_for_host(
        name, scenario, resolution_override, host, sc.SCENARIO_WALL_TIMEOUT_SECONDS
    )
    if isinstance(prepared, str):
        msg = f"{name}: benchmark is inapplicable: {prepared}"
        raise SystemExit(msg)

    return prepared


def report(name: str, data: StandardRun) -> None:
    stats = data["stats"]
    state = "OK" if data["result"]["success"] else f"FAIL {data['result']['error']}"
    print(
        f"{name}: {state} in {stats['wall_time_seconds']}s, "
        f"{stats['decisions']} decisions, {stats['conflicts']} conflicts"
    )


class _Arguments(argparse.Namespace):
    scenario: str
    cprofile: bool
    limit: int
    resolution: str | None


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("scenario", help="bare name or toml_stem:name")
    parser.add_argument(
        "--cprofile",
        action="store_true",
        help="profile in-process and print the top functions by self time",
    )
    parser.add_argument("--limit", type=int, default=30)
    parser.add_argument(
        "--resolution",
        choices=[strategy.value for strategy in ResolutionStrategy],
        default=None,
        help="Explicit resolution strategy (default: scenario setting or highest)",
    )
    args = parser.parse_args(argv, namespace=_Arguments())

    resolution_override = (
        ResolutionStrategy(args.resolution) if args.resolution is not None else None
    )
    try:
        name, scenario = find_scenario(args.scenario)
        inputs = build_inputs(name, scenario, resolution_override, host=None)
    except (TypeError, ValueError) as exc:
        parser.error(str(exc))

    if not args.cprofile:
        report(name, sc.resolve_scenario(**inputs))
        return

    profiler = cProfile.Profile()
    data = profiler.runcall(sc.resolve_scenario, **inputs)
    report(name, data)
    pstats.Stats(profiler).sort_stats("tottime").print_stats(args.limit)


if __name__ == "__main__":
    main()
