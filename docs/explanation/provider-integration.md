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

| Setting                  | What it controls                                                           |
| ------------------------ | -------------------------------------------------------------------------- |
| `metadata_versions`      | How many of the newest versions to prefetch when an index listing arrives. |
| `root_metadata_versions` | The first batch for a constrained root requirement.                        |
| `lookahead_versions`     | How many extra versions to prefetch before scanning candidates.            |

Set a window to zero to turn off that prefetch. Nab still fetches metadata it needs for a decision.
Without a setting, Nab uses the transport's recommendation when available.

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

- The provider shares a candidate view when all tag groups admit the same files.
- Each target still ranks wheels, validates metadata and evaluates markers.
- The index can save ordered files and exclusion counts from an ordinary multi-target filter. The
  provider checks the saved filter's scope before reuse. It can still use the full index page after
  a policy change or when reporting a failure.
- Decisions and learned conflicts belong to the current resolve.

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

Use `nab_project.resolve.resolve_with_coordinator()` when you already have an open fetch handle and
the requirements to resolve. The handle implements `nab_project.resolve.ProjectFetchPort`, which
adds index names, prefetch settings, and a build-preparation capability to `FetchPort`.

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

One resolution can run several searches over the same files and prepared metadata.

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

| Kept for the resolution                    | Kept for one search                                            |
| ------------------------------------------ | -------------------------------------------------------------- |
| File listings and prepared metadata        | Version ranges and attempted release files                     |
| Stable file IDs across exact-file searches | Decisions and learned conflicts under the current restrictions |

For example, a query checking whether a yanked wheel is needed may allow only non-yanked files for
that project. The query gets fresh decisions but keeps the prepared dependencies.

A check of prepared metadata leaves unread dependencies unconstrained. If it still finds a conflict,
preparing more files cannot invalidate that proof. A check that finds no conflict may need to run
again when more metadata arrives.

### Reconsidering release choices

Before building an older source distribution, release search can use a conflict it already found.

```text
Read one file's dependencies
  → Find a conflict with an earlier choice
  → See that the next file needs a build
  → Keep the conflict and reconsider the earlier choice
```

A catalogue implements `allows_metadata_lookahead()` to say which metadata it can read early. A
wheel or an archive with a metadata sidecar can supply dependencies without a build.

### Native fallback after a yanked file

When the ordinary target search encounters a yanked file that needs admission, nab starts a
`YankSearchProvider` for that target with `from_requirements()`. Each query shares the same
candidate identities and prepared metadata. The first query tries non-yanked files. PubGrub learns
conflicts from each file's dependencies and uses them when revising earlier choices.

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

- The target provider can try releases when every compatible file at the blocked version is yanked
  and the input bounds allow another live version.
- The checkpoint comes after one tenth of the regular solver round budget. The release trial may
  spend at most that many of the remaining rounds.
- If the release trial yields, the exact-file search resumes with its decisions and conflicts.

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

Use `nab_candidates.admission.YankAdmissionSearch` if you already drive the solver and need to check
yanked files.

1. Implement `AdmissionCatalogue` to expose candidates, prepared dependencies, ranges and original
   pins. Give each candidate a package key, base project, release label and yank status. Those
   attributes satisfy `nab_candidates.records.CandidateIdentity`.
2. Subclass `YankAdmissionSearch` and provide the catalogue. Pass `run()` a callback for one
   `AdmissionScope`. The scope says which prior choices must remain fixed and which packages need a
   non-yanked file. Scoped queries share the round limit.
3. Call `check()` before reading a yanked file's metadata. Pass the file, current selection and
   scope. The result can allow the read, rule out the selection or say that more metadata is needed.
4. After a successful search, use `explain()` to recover the pin that permitted each yanked file. If
   `app` requires `lib==2.0`, for example, the explanation identifies `app` as the parent.

Keep previously cached facts unchanged. Mark unavailable listings in `missing_listings` before
returning from the listing query. Set `refresh_incomplete=True` if new facts can resolve a
previously inconclusive check.
