# Embed the resolver in your own tool

Install the PubGrub resolver with `pip install nab-resolver`. It has no dependencies. Your tool
supplies a provider that names packages, orders versions and reports dependencies.

## What you supply

If you subclass `BaseProvider`, implement these five methods:

- `choose_version` returns a version inside the range, or `None` if none fits.
- `has_satisfying_version` returns whether a version fits. The check must preserve subsequent
  version choices.
- `get_dependencies` returns the dependency range for each package required by this version.
- `prioritize` returns a sort key for an undecided package. Lower keys go first. Integers, tuples of
  integers, and other keys supporting `<` satisfy `DecisionPriority`. Use keys that can be compared
  with one another throughout the solve.
- `widen_decision` returns a range that can replace the selected version in clauses, or `None` to
  keep the version alone.

Widen a decision only when the clause applies throughout the wider range. Returning `Range.full()`
for versions with different dependencies can make a solvable graph fail. If you widen decisions,
implement `narrow_for_display` so failure reports show the affected versions.

`ResolverProvider` in `nab_resolver.resolver` documents all eleven, and its docstrings are the full
contract. Subclassing is optional: the resolver accepts any object satisfying that protocol.

Within one resolution, `get_dependencies(package, version)` must describe the same dependencies on
every call. Keep each returned mapping unchanged until the resolution finishes, including result
construction. Range values must be immutable. Returning a fresh equal mapping is allowed. Use
distinct package/version keys for candidates with different dependencies, or start a new resolution.
`widen_decision` may return a different parent range on a later decision, provided it still
satisfies its contract.

Which candidates you can use may change as the resolver selects dependencies. Check the active
requirements and your prerelease and yanked-file rules before preparing a candidate. If you widen a
range, it must also be valid for versions that could become eligible later in the search.

## A provider over an in-memory graph

Packages are strings and versions are integers here. A package can be any hashable value. Versions
must also be hashable and ordered by their range type. Their hashes must remain stable while
retained by the resolver, and equal versions must have equal hashes.

```python
from collections.abc import Mapping

from nab_resolver.errors import ResolutionError
from nab_resolver.ranges import Range
from nab_resolver.resolver import BaseProvider, Resolver
from nab_resolver.types import RangeProtocol

Graph = Mapping[str, Mapping[int, Mapping[str, Range[int]]]]


class NewestFirstProvider(BaseProvider[str, int]):
    """Answer from an in-memory graph, preferring the newest version."""

    def __init__(self, graph: Graph) -> None:
        self._graph = graph

    def _versions(self, package: str) -> list[int]:
        """Every known version of ``package``, newest first."""
        return sorted(self._graph.get(package, {}), reverse=True)

    def choose_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> int | None:
        return next((v for v in self._versions(package) if v in version_range), None)

    def has_satisfying_version(
        self, package: str, version_range: RangeProtocol[int]
    ) -> bool:
        return any(v in version_range for v in self._versions(package))

    def get_dependencies(self, package: str, version: int) -> Mapping[str, Range[int]]:
        return self._graph.get(package, {}).get(version, {})

    def prioritize(
        self,
        package: str,
        version_range: RangeProtocol[int],
        conflict_counts: Mapping[str, int],
        culprit_counts: Mapping[str, int] | None = None,
    ) -> int:
        return sum(1 for v in self._versions(package) if v in version_range)

    def widen_decision(self, package: str, version: int) -> RangeProtocol[int] | None:
        return None
```

Counting the versions still in range is PubGrub's usual `prioritize` heuristic: the most constrained
package gets decided first. `conflict_counts` tracks a package's own discarded decisions and
`culprit_counts` the ones it caused elsewhere, for a provider that wants to move either kind to the
front.

To use these counts, put the integer returned by `nab_resolver.priority.compute_tier` first in your
priority key. Lower tiers are tried first. The helper moves a package forward when its decisions are
repeatedly discarded, and moves it back when it is blamed much more often than any other package.
Your provider chooses how to break ties.

## Resolving

`solve` takes one range per required package and returns the pins, the dependency edges it crossed,
and the roots you named. Its second argument, `constraints`, narrows a package that something else
pulls in without requiring the package itself.

```python
graph: Graph = {
    "app": {1: {"http": Range.at_least(2), "json": Range.full()}},
    "http": {
        3: {"json": Range.at_least(2)},
        2: {"json": Range.less_than(2)},
    },
    "json": {2: {}, 1: {}},
}

solution = Resolver(NewestFirstProvider(graph)).solve({"app": Range.singleton(1)})

print("roots:", solution.roots)
for package, version in sorted(solution.pins.items()):
    print("pin:", package, version)
for parent, child in solution.edges:
    print("edge:", parent, "->", child)
```

```text
roots: ('app',)
pin: app 1
pin: http 3
pin: json 2
edge: app -> http
edge: app -> json
edge: http -> json
```

`resolve` is the same call, returning `solution.pins` alone.

`pins` holds only the packages reachable from the roots, so one decided on a branch the resolver
later abandoned is filtered out. Building it walks the graph back through your provider, so cache
`get_dependencies` by package and version.

### Checking an existing selection

When a runtime has one candidate per package, use
`nab_resolver.result.walk_selected(roots, lookup, dependency_names)` to walk the packages reachable
from your roots. Pass a function that takes a package name and returns the selected candidate. If
you used to pass a mapping as the second argument, pass its `.get` method instead.

`dependency_names` receives a name and its candidate. Return its dependencies after checking the
requirements and constraints. If either callback returns `None`, the walker raises
`IncompleteSelectionError`. Discard the partial walk before solving.

### Finding which requests need a package

Use `nab_resolver.result.dependency_origins` on a finished graph when several requests can share
dependencies. Give it a mapping from each request to its direct package keys and a function that
returns the dependencies of a key. It reads each key once, handles cycles and lists the requests in
their original order.

```python
from nab_resolver.result import dependency_origins

requests = {"application": ["app"], "client": ["http"]}
origins = dependency_origins(requests, lambda name: graph[name][solution.pins[name]])
assert origins["json"] == ["application", "client"]
```

Keep an extra and its base package as separate keys when they have different dependencies. Include
the base package in the extra's dependencies so a request for the extra also reaches the base.

### Fetching metadata on an event loop

Use `solve_async` when the provider needs to await a listing or a metadata response. For example,
let `fetch_releases` return a project's versions and dependencies in the graph format above.

```python
async def solve_from_index(fetch_releases):
    cache = {}
    provider = NewestFirstProvider(cache)

    async def prepare(package, allowed):
        if package not in cache:
            cache[package] = await fetch_releases(package)

    return await Resolver(provider).solve_async({"app": Range.full()}, prepare=prepare)
```

The resolver picks a package and sends the provider its current decisions before awaiting
`prepare(package, allowed)`. It then passes the same range, including constraints, to
`choose_version`. To fetch metadata for just one version, use the same selection rule as
`choose_version` with that range. Keep the listing available for `has_satisfying_version`, which may
need to check a wider range when a constraint excludes every candidate.

Priority and readiness checks run before preparation, so they must handle an empty cache.
Backtracking can request the package again with a different range. Cache dependencies by package and
version through result construction. The caller owns the event loop and any background tasks.
Cancellation and fetch errors leave the solve immediately.

If a background listing changes another package's priority during the wait, return that package's
key in an iterable from `prepare`. The next scan can ask the provider to rank just the affected
packages again. For example, prioritizing a missing project can expose a conflict before the
installer downloads unrelated wheels. Return `None` when priorities have not changed.

If the current package should wait, update its priority or readiness and return
`nab_resolver.resolver.Reschedule()` from `prepare`. This skips `choose_version` for this round. The
resolver keeps its earlier decisions and ranks the package again. Pass other package keys in
`Reschedule(changed)` if their priorities changed too.

For example, a failed metadata read can become irrelevant if another dependency rules out the
parent. Cache the error, mark the package unready and return `Reschedule()` once. If the same read
is still required, raise the error. The resolver can pick the package again immediately. Each
attempt counts toward the round limit.

### Candidates discovered during resolution

When reading metadata can reveal another candidate, pass `availability_generation` to `Resolver`.
The callback returns an integer that increases when the provider discovers new choices. The solver
retries a missing candidate after other packages make progress. Once all queries are exhausted, the
provider must be able to rule out that candidate whenever the same decisions and requirements hold.

If eligibility depends on earlier choices, implement `receive_partial_solution_hint` to read the
current positive ranges and selected versions. An optional `receive_decision_scan_hint` gets the
same kind of snapshot before the readiness checks. Both snapshots contain your provider's package
keys and stay fixed if you retain them across later decisions or backtracking.

## Reading a failure

The requirements below pin `http` to 2 and rule out the only `json` it can use. `ResolutionError`
carries the finished report as its message.

```python
try:
    Resolver(NewestFirstProvider(graph)).resolve(
        {"http": Range.singleton(2), "json": Range.at_least(2)}
    )
except ResolutionError as error:
    print(error)
```

```text
because http 2 depends on json (-inf, 2)
because your project depends on json [2, +inf)
so http 2
because your project depends on http 2
so your project's requirements cannot be satisfied
```

A `so` line is the clause the lines above it prove, and what it names cannot hold: `so http 2` rules
that version out rather than choosing it.

That report has already been through the provider's `narrow_for_display` and the resolver's
`format_range`, so re-rendering from `error.incompatibility` means supplying both again. Walk its
`cause_left` and `cause_right` when you want the proof as a tree rather than as text.

When narrowing a proof adds a line about unavailable versions, `error.unavailable_ranges` records
the package and range from that line. Applications can use these ranges alongside the availability
clauses to explain why a release was filtered.

Catch `ResolutionTerminatedError` before `ResolutionError` to handle limits and resolver faults
separately from conflicts. `ResolutionLimitError` reports an exhausted work budget;
`ResolutionInvariantError` reports inconsistent provider or solver state, including a
`ResolutionStalledError` when a conflict loop stops making progress. A stalled error can carry a
diagnostic `incompatibility`, and these errors do not prove the requirements unsatisfiable.

## Bringing your own range type

Use `Range` with hashable versions that can be ordered against each other. Integers work for a
simple graph. For Python packages, `packaging.version.Version` sorts releases in version order.

To use your own range type, pass it to `Resolver` as `range_type`. It must implement
`RangeProtocol`. Pass a `root_version` that `range_type.singleton()` accepts for the virtual root.
If the type's string representation is hard to read in a constraint, also pass `format_range`. Nab
uses these arguments for PEP 440 version ranges.

The constructor also accepts a `RangeFactory` that produces compatible ranges with `full()`,
`empty()`, and `singleton(version)`. Use the same representation for solver decisions and the
constraints you supply.

Use `left.intersect(right)` or `left.union(right)` to combine terms for the same package. Both raise
`ValueError` if the packages differ. Intersection returns a term even when its range is empty. Union
returns `None` if every possible selection satisfies the combined term.

(resolve-a-prepared-catalogue)=

## Resolve Python package files

If your installer already finds wheels and source distributions,
[pass its files and metadata to nab-candidates](resolve-package-files.md). For a resolver with its
own search loop, see
[checking yanked files](../explanation/provider-integration.md#check-yanked-files-in-a-custom-search).

(the-supported-api)=

## Supported nab-resolver imports

Import these names from the modules listed below. Import paths and APIs can change between 0.0.x
releases, so pin the version you tested.

- `nab_resolver.resolver` exports `Resolver`, `ResolverProvider`, `BaseProvider`,
  `ResolverObserver`, `ResolverStats`, `Solution`, `Reschedule`, `DEFAULT_MAX_ITERATIONS`.
- `nab_resolver.root` exports the virtual root `ROOT` and its type, `RootPackage`.
- `nab_resolver.priority` exports `compute_tier`.
- `nab_resolver.ranges` exports `Range`, `IntegerRangeMembership`.
- `nab_resolver.types` exports `RootRequirement`, `Term`, `Incompatibility`, `IncompatibilityCause`,
  `RangeProtocol`, `RangeFactory`.
- `nab_resolver.errors` exports `ResolutionError`, `ResolutionTerminatedError`,
  `ResolutionLimitError`, `ResolutionInvariantError`, `ResolutionStalledError`.
- `nab_resolver.diagnostics` exports `DiagnosticMessage`, `Suggestion`, `error_message`,
  `suggestion_lines`.
- `nab_resolver.proofs` exports `DependencyCause`, `dependency_terms`, `external_clauses` and
  `select_dependency_causes`.
- `nab_resolver.result` exports `IncompleteSelectionError`, `dependency_origins` and
  `walk_selected`.
- `nab_resolver.testing` exports `ProviderScenario`, `ProviderConformanceError`, `check_provider`,
  `check_provider_scenarios`.

## Checking a provider

`check_provider_scenarios` runs reusable checks with a factory that builds your provider from each
scenario's graph and requirements:

```python
from nab_resolver.testing import check_provider_scenarios

check_provider_scenarios(
    lambda scenario: NewestFirstProvider(scenario.graph),
    packages=("a", "b", "c"),
    versions=(1, 2),
    range_type=Range,
)
```

The suite checks conflicts, cycles, constraints and backtracking. It repeats metadata queries,
changes root order and tries every combination in each small fixture to check both solutions and
failures.

Supply three distinct package keys, two distinct version keys and your range class. `check_provider`
accepts custom fixtures and an explicit search budget. List every available version and its
dependencies in the fixture. Those dependencies must stay the same throughout the check. If the
provider gives a different answer, `ProviderConformanceError` names the scenario and explains what
failed. Read its `scenario` attribute to identify the failing fixture.

Use `probe_state` to return an independent snapshot of decision state around
`has_satisfying_version`. Exclude caches and diagnostics from that snapshot.
