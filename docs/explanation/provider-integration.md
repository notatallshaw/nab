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

- `requirement_text`: Full declaration with normalized formatting and markers.
- `dependency_specifier`: Parent's version restriction, preserving `~=`; empty means unrestricted.
- `parent_name`, `dependency_name`: Canonical package names.
- `dependency_extras`: Requested dependency features, such as `socks` in `requests[socks]`.
- `requirement_condition`: Condition text, or `None`.
- `required_for_parent_extras`: Parent extras activating the requirement.
- `required_without_parent_extras`: Whether the requirement applies without a parent extra.

Declarations reflect the target, activated extras and metadata overrides. The underlying
`lock.dependency_requirements` is `None` when collection is disabled.

## What each search can reuse

A resolution can run several searches over the same catalogue. Keep the catalogue's file identities
stable and record prepared dependency metadata as it becomes available. The following diagram shows
where the shared state ends.

```text
Catalogue for one set of sources
  File listings and prepared metadata
      │
      ├── Release search
      │     Version ranges and the file tried for each release
      │
      └── Exact-file searches
            Stable file IDs shared across scopes
            │
            ├── One query's decisions and learned conflicts
            │
            └── A check of already prepared metadata
                  Fixed choices and local file IDs
```

Release search can reuse a file's prepared dependencies if the search widens to exact files. Each
exact-file query starts fresh decisions and dependency ranges because its restrictions can differ.
For example, a query that checks whether a yanked wheel is necessary may allow only non-yanked files
for that project.

A check of prepared metadata can rule out a selection without reading new dependencies. The check
leaves unread dependencies unconstrained. An incompatibility found under those assumptions remains
valid as more metadata arrives. A check that finds no conflict may need to run again as the
catalogue gains facts.

### Reconsidering release choices

A root bound can rule out a release before the solver makes any choices. The scan uses conflicts
with selected versions to decide whether revising an earlier choice could help.

A catalogue can use `allows_metadata_lookahead()` to decide which files may be prepared during
lookahead. A wheel or a source archive with metadata served separately can supply dependencies
without running a build backend.

```text
Prepared file requires a dependency range
  └── A selected parent imposes a disjoint range or a direct root has a compatible alternative
        └── Next file would need a source build
              ├── Keep the incompatibility from the prepared file
              └── Reconsider the conflicting choice with PubGrub
```

The installer supplies the preparation policy. Release search derives the conflict from the prepared
dependencies and carries the work into the rest of the solve.

### Native fallback after a yanked file

When a file needs yank admission during the ordinary target search, `YankSearchProvider` first tries
non-yanked files. PubGrub learns conflicts from each exact file's prepared dependencies and uses
them when revising earlier choices.

```text
Ordinary target search encounters a file that needs yank admission
  └── Search individual non-yanked files
        ├── Find a selection or prove a conflict
        │     └── Return the result
        └── Find a pin that may permit a yanked file
              ├── Same release as in the ordinary search → check admission
              └── Another yanked release → try live releases first

An unrestricted file search reaches its checkpoint
  └── Try live releases while retaining the exact-file search
        ├── Valid selection → use the selected files
        └── Trial ends → resume the exact-file search
```

The target provider can try releases when all compatible files at the blocked version are yanked and
the input bounds permit another live version. The checkpoint applies to the unrestricted file
search, including after it starts checking yank admission. It comes after a tenth of the regular
solver round budget. The alternate search may spend at most that many of the remaining rounds, and
the resumed search keeps its decisions and learned conflicts.

### Retry after discovering a source

A dependency can name a direct URL when the installer prepares a file. If this adds a source,
restart with a fresh catalogue so the solver can see all choices for that project.

```text
Prepare a file
  └── Read a dependency that names a new source
        ├── Keep downloaded files and metadata for those files
        └── Start a catalogue for the new source set
              └── Rebuild file IDs, dependency ranges and proofs
```

An observed URL adds a choice. A root requirement, constraint or dependency of a selected file still
determines whether the installer may use that choice. Carry the remaining work budget into the new
search so discovering sources consumes the same overall resolution limit.

## How the file search represents a yank

The exact-file search gives a selected file a separate solver node for its metadata. A yanked file
also has a node for the reason that permits it.

```text
Selected yanked wheel
  ├── Metadata ────────────► Prepared dependencies
  │   ready once an active pin permits the wheel
  └── Admission reason ────► Exact parent choices that supply the pin
```

The admission reason can come directly from an input requirement or constraint. A dependency pin
needs a path from an input requirement through selected files. The reason records those file
choices, so backtracking over a parent also invalidates any permission that depended on it. If
another selected parent supplies the pin, the solver can choose that reason instead.

These nodes let the solver check permission before preparing a yanked wheel and reuse the
dependencies it has already prepared. The install plan exposes the selected files, their dependency
edges and the admission reasons.

## Check yanked files in a custom search

Use the lower-level `nab_candidates.admission.YankAdmissionSearch` if you already run the resolver
yourself and need to check yanked files. For example, a selected version of `app` might require
exactly `lib==2.0`. If the file for that version of `lib` is yanked, the search can report `app`'s
dependency as the reason it was allowed.

Implement `AdmissionCatalogue` to expose your candidates, their known dependencies, version ranges
and original pins. Each candidate supplies its solver key, base project, release label and yank
status as attributes that satisfy `nab_candidates.records.CandidateIdentity`. Metadata records
supply dependency ranges and original pins. The host can keep its own fields on those records.

Subclass `YankAdmissionSearch` to provide the catalogue. Pass `run()` a callback that resolves one
`AdmissionScope`. The scope specifies which earlier choices must stay fixed and which packages need
a non-yanked file. The searches share one work limit.

Before reading a yanked file's metadata, call `check()` with the candidate, current selection and
scope. It can allow the read, rule out that selection, or report that the available metadata is
insufficient. Record missing listings in `missing_listings` before returning from the listing query.
Keep previously cached facts unchanged. With `refresh_incomplete=True`, adding facts allows the
search to revisit an inconclusive result. After a successful search, `explain()` returns the source
of the pin for each selected yanked file.
