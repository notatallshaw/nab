# Using the provider and fetch coordinator

For package responsibilities and imports, see [the package map](packages.md).

## Prefetch windows

```python
from nab_project.resolve import resolve_for_targets
from nab_provider.fetch_port import PrefetchSettings

settings = PrefetchSettings(metadata_versions=0, lookahead_versions=64)
result = resolve_for_targets(
    project_path, transport, targets=targets, prefetch_settings=settings
)
```

`metadata_versions` sets how many of the newest versions to prefetch when an index listing arrives.
`root_metadata_versions` limits the initial batch for a constrained root requirement.
`lookahead_versions` sets how many extra versions to prefetch before scanning candidates. Set a
window to zero to disable that prefetch. Nab still fetches metadata it needs to decide whether a
candidate can be used. An omitted setting uses the transport's recommendation if it has one.

The fetch coordinator can use these optional interfaces to decide what to prefetch.

- `MetadataPrefetchHints` limits requests for root packages to versions allowed by their root
  requirements.
- `MetadataArtifactHints` chooses a wheel within each release using the provider's wheel ranking for
  the target.
- `MetadataPrefetchAdmission` skips a release when every candidate wheel for that request rules out
  the target Python. Missing or malformed Python bounds allow the request. A skipped release leaves
  its place in the window empty. See
  [how Nab compares Python versions](../reference/target-environment.md).
- `MetadataPrefetchDeferral` lets Nab wait for a dependency's version range before prefetching a
  prerelease. `first_matching_version` then applies the same selection rules as a required request,
  including explicit prerelease requests and prerelease-only fallback. `prefetch_in_range` requests
  metadata for that candidate. Later constraints can trigger ordinary fetches and lookahead.
- `RequiredWheelPrefetch` lets the provider offer the only admissible remote wheel for a required
  package when the index supplies no metadata sidecar. The coordinator overlaps these reads after
  the origin has served a partial wheel read and there is spare fetch capacity.

Custom fetch coordinators can implement just the interfaces they use. Automatic version deferral and
admission apply to the default prefetch window and the built-in provider. Package overrides disable
the Python-bound check. A version preference also postpones default prefetch for a transitive
dependency, except when overrides or lowest-version ordering apply.

## Cache-only fetches

```text
cache hit  -> validate digest and freshness -> provider
cache miss -> start worker -> index client
```

With one unrouted disk cache, `nab-project` checks fresh parsed listings and metadata before
starting its fetcher thread. `nab-index` owns those checks and `IdleClosableTransport`, which lets
an unused transport close without an event loop. Other transports keep the normal worker lifecycle.

Use the coordinator's `request_listing`, `request_metadata` and artifact request methods to submit
work. These methods register the waiting caller before the fetch starts. At shutdown, the index
clients finish their cache writes and the coordinator closes their shared transport.

Direct coordinator callers opt in with `start_on_demand=True`; explicit `start()` still waits for a
ready worker.

## Shared candidate preparation

```text
listing -> policy/Python filters -> tag groups
                                       |
target tags -> admission answers -> candidate view -> resolver
```

The provider shares a candidate view only when all tag groups have identical admission answers. Each
target retains wheel ranking, metadata validation and marker evaluation. The index can persist the
ordered files and exclusion counts for an ordinary multi-target filter. The provider checks the
scope of a saved view before applying it. The complete source page remains available for policy
changes and failure diagnostics. Solver decisions and learned clauses belong to the current resolve.

## Previous-lock preferences

`nab-project` projects a saved PEP 751 lock onto each target's combined extras and groups.
`LockPreferences` supplies versions to `nab-provider`, which checks live candidates, metadata and
artifacts. The CLI exposes this policy through
[`--lock-policy prefer-existing`](../reference/cli.md#--lock-policy-resolveprefer-existingreuse).

With `prefer-existing`, the project:

1. Tries the saved dependency graph against current package information.
2. Discards the trial provider and solver if the graph changes or cannot be reused.
3. Starts fresh solving with the saved versions as preferences.

Old dependency declarations and artifact records are not reused.

`LockPolicy.REUSE` checks the saved solution before live resolution. Unsupported mutable or file
sources use live resolution. An accepted lock stays unchanged and no index transport is created;
remote freshness is not checked.

The CLI selects the policy and reports whether the saved lock was reused.

## Driving the provider without networking

```python
from nab_provider.provider import Provider
from nab_provider.ranges import VersionRange
from nab_provider.testing import make_coordinator, make_metadata, make_wheel
from nab_resolver.resolver import Resolver

coordinator = make_coordinator(
    listings={
        "app": [make_wheel("1.0", package="app")],
        "lib": [make_wheel("2.0", package="lib")],
    },
    metadata_by_version={
        "1.0": make_metadata("app", "1.0", "lib"),
        "2.0": make_metadata("lib", "2.0"),
    },
)
provider = Provider(coordinator)
resolver = Resolver(
    provider,
    range_type=VersionRange,
    root_version="0",
    format_range=provider.format_range,
)
print(resolver.resolve({"app": VersionRange.full()}))
```

Here `make_coordinator` supplies an in-memory implementation of `FetchPort`. To use your own HTTP
session and downloader, provide an implementation of that interface. The fetcher stores queued
results in the shared index. `materialize_source(request)` returns the source tree and its metadata
directly. `build_sdist_metadata(...)` returns the built metadata. The provider caches it by sdist
version and URL and checks it for each target. Use `nab_project.resolve.resolve_for_targets` when
resolving a project.

### Collect active dependency declarations

```python
result = resolve_for_targets(
    project_path, transport, targets=targets, include_dependency_requirements=True
)
result.raise_for_failure()
for target_result in result.target_results:
    requirements = target_result.dependency_requirements()
```

Read `requirements[parent][dependency]` to get the declarations for that dependency. Both keys are
canonical package names. An empty graph returns `{}`. If the target failed, the method raises its
resolution error. If declarations were never collected, resolve with
`include_dependency_requirements=True`. Root requirements and user constraints are separate.

For a single target, `target_result.require_lock()` returns its lock or raises its resolution error.
Use the optional `lock` attribute when collecting just the successful targets.

| Record field                     | Contains                                                                |
| -------------------------------- | ----------------------------------------------------------------------- |
| `requirement_text`               | Full declaration with normalized formatting and markers                 |
| `dependency_specifier`           | Parent's version restriction, preserving `~=`; empty means unrestricted |
| `parent_name`, `dependency_name` | Canonical package names                                                 |
| `dependency_extras`              | Requested dependency features, such as `socks` in `requests[socks]`     |
| `requirement_condition`          | Condition text, or `None`                                               |
| `required_for_parent_extras`     | Parent extras activating the requirement                                |
| `required_without_parent_extras` | Whether the requirement applies without a parent extra                  |

Declarations reflect the target, activated extras and metadata overrides. The underlying
`lock.dependency_requirements` is `None` when collection is disabled.

## Reuse scoped artifact preference

`nab-provider` supplies `nab_provider.preference.PreferenceSearch` for hosts that prefer working
non-yanked artifacts before admitting a permitted yanked artifact. It shares the ancestor proofs,
scoped queries and known-metadata checks used by nab's Python provider. The module's runtime imports
require only the standard library and `nab-resolver`; the host retains metadata preparation and
acquisition policy.

Implement `PreferenceCatalogue` for your candidate identities, dependency facts, version ranges and
original pin declarations. Candidate listings and identities stay fixed during a search. Prepared
facts are immutable and the cache may only gain entries. With `refresh_incomplete=True`, a larger
cache permits rechecking an incomplete proof. Record missing listings before returning their
queries.

Subclass `PreferenceSearch` to expose your catalogue and retain solver statistics, then call `run`
with a callback that resolves one `PreferenceScope`. Before preparing a yanked artifact, call
`check` with that candidate and the selected assignment. Its result either allows preparation, rules
out that assignment, or reports an incomplete proof. `run` schedules prerequisite queries and shares
their work budget. Terminal resolver errors retain their classification. After resolution, `explain`
identifies the selected input or dependency pins permitting each yank; the host constructs its own
final result and diagnostics.
