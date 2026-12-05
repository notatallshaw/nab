# Distribution responsibilities

Installing `nab` brings in the libraries used by the CLI:

```text
nab CLI
   |
   v
nab-project: resolve_for_targets
   |
   v
nab-provider ----> nab-markersets
   |    |
   |    +-------> nab-candidates ----> nab-resolver
   |                                       ^
   +---------------------------------------+
   |
   v
FetchPort: nab-project's FetchCoordinator ----> nab-index
```

`nab_provider.fetch_port.FetchPort` is the interface the provider uses to ask for package files and
metadata. Nab supplies a `FetchCoordinator` that handles those requests using `nab-index`.

The CLI loads configuration and writes output; `nab-project` orchestrates resolution and builds
lockfile data. Library APIs, including import paths, can change between 0.0.x releases. When
embedding a component, pin the version you tested.

## Package responsibilities

| Distribution     | Owns                                                                                                      |
| ---------------- | --------------------------------------------------------------------------------------------------------- |
| `nab-resolver`   | Generic PubGrub solving over abstract versions and ranges; standard library only                          |
| `nab-markersets` | Marker parsing, composition, algebra and bounded conversion reuse; callers own reuse lifetimes            |
| `nab-candidates` | Searches releases and individual files, tracks their dependencies, and proves admission for yanked files  |
| `nab-provider`   | Target and tag compatibility, active requirements, metadata preparation and Nab's file-selection policies |
| `nab-index`      | Simple API, HTTP cache, wheel range reads, archive/VCS fetches and local indexes                          |
| `nab-project`    | Fetch coordination, workspaces, PEP 517 builds, locks, downloads and resolve orchestration                |
| `nab`            | Configuration, CLI commands and output                                                                    |

When a lock may need a yanked file, `nab-provider` supplies compatible candidates and their active
dependencies for the target Python, platform and extras. It applies Nab's release ordering and
metadata policies and reports preparation errors. `nab-candidates` checks which files can form one
solution and proves which exact pin permits each selected yanked file. It represents the
dependencies and permissions as constraints for `nab-resolver`. An installer with its own finder and
metadata reader can supply the same inputs directly to `nab-candidates`.

`nab-project` reads project files and PEP 723 script metadata into the declaration view used by
resolution and saved-lock validation. The CLI selects the input format and applies configuration
layers, including a script's inline `[tool.nab]`. Script parsing never imports the script, and
selecting a script does not discover an enclosing workspace.

Dependency input imports also belong to `nab-project`: it reads selected project, group, extra and
static build declarations from local trees or pinned source archives. `nab-index` reads archive
members without extracting a tree; `nab-provider` expands references between the separately
installed projects and carries their extra conditions. Imported project configuration and build
backends are never executed.

The CLI compiles lock plan configuration into project declarations. `nab-project` owns the prepared
declaration view and checks its original inputs during resolution and saved-lock validation.
`nab-index` stores the declaration files read from source archives so cache maintenance and offline
reads use the same record format. The project’s selection planner checks conflicts and combines the
selected roots for one installation. The provider binds selected extra markers while preserving
their environment conditions.

`nab-project` also emits its generated TOML. Its writer uses a fixed layout for locks and synthetic
build projects; it does not preserve source formatting or comments. Datetime values use a `T`
separator.

### Matrix ownership

```python
from nab_provider.tags import PlatformSpec
from nab_provider.target import Matrix, MatrixInclude

matrix = Matrix(
    python=">=3.10,<3.16",
    platforms=(PlatformSpec("linux_x86_64"),),
    include=(MatrixInclude(python="==3.15", free_threaded=True),),
)
targets = matrix.expand()
```

The provider expands and deduplicates targets and validates interpreter/ABI combinations. The CLI
parses and renders the declarations. The project layer checks project metadata and whether the
results can share a lock.

## Dependencies between packages

```text
nab-resolver   ->  standard library
nab-candidates ->  nab-resolver, packaging
nab-markersets ->  nab-resolver, packaging
nab-provider   ->  nab-candidates, nab-markersets, nab-resolver, packaging
nab-index      ->  nab-candidates, nab-provider, nab-resolver, packaging
nab-project    ->  nab-candidates, nab-markersets, nab-provider, nab-index, nab-resolver, packaging
nab            ->  nab-candidates, nab-markersets, nab-provider, nab-index, nab-project, nab-resolver
```

This shows internal dependencies and released `packaging`. `nab-index` uses the provider's file
records, index configuration and fetch errors. Its Simple API client uses `nab_resolver.diagnostics`
to explain malformed index responses. `nab_candidates.records` supplies comparison for candidate and
file records. The provider keeps its record construction and copying helpers. Fixed fields use
`Final` annotations without runtime write guards.

The resolver counts discarded decisions for each package and records which earlier packages it
blames for them. The Python provider uses `nab_resolver.priority.compute_tier` to rank packages by
those counts. Within a tier it considers the number of candidates, then tries an extra before its
base package if the counts are equal.

The native provider and `PythonFileResolution` both use
`nab_candidates.lookahead.scan_release_batch` to walk the releases in the order supplied by the
caller. The scan limits checks against earlier decisions and can ask the caller to reconsider a
repeated blocker. The native provider fetches metadata and records explanations for rejected files.
An installer supplies its prepared metadata. Both use `nab_candidates.lookahead` to check
dependencies against root requirements, selected versions and derived bounds.

An installer with its own finder can use `nab_candidates.release_search.PythonFileResolution` to try
releases before widening to individual files. The catalogue retains each file’s original
declarations across backtracking, and the searches share one work budget.

The catalogue also decides which files it can prepare during release lookahead. When preparing the
next file requires a build, the search can use metadata it already has to revisit the selected
parent that imposed a conflicting dependency range or a direct root with a compatible alternative.
The installer supplies the preparation policy.

Nab starts its native fallback with exact files and lets PubGrub resolve conflicts from their
prepared dependencies. The target provider can use `PythonFileResolution` to try remaining live
releases when the file search encounters a different admission requirement or reaches its
checkpoint. When both searches reach the same yanked release, the provider checks admission in the
exact-file search. It applies the target's prerelease ordering and checks which original pin permits
any yanked file it selects.

## Diagnostic suggestions

```text
owning package -> DiagnosticMessage / Suggestion
              -> ResolutionMessage
              -> CLI output
```

`nab-resolver` supplies message types; `nab-provider` adds package evidence and terminal-error
rendering. Policy decisions stay with their owning packages. Candidate rejections retain suggestions
for terminal-error reporting.

If several failures suggest the same fix, the CLI prints the suggestion once per command and reports
each cause. A library can track which suggestions it has shown or format the errors itself.

For prefetch controls, saved-version preferences and an offline provider example, see
[using the provider and fetch coordinator](provider-integration.md).

## Python 3.15 imports

```python
__lazy_modules__ = ("nab_provider.target",)

from nab_provider.target import Matrix
```

Nab uses [explicit lazy-import declarations](https://peps.python.org/pep-0810/#semantics) on Python
3.15, including direct library imports. Earlier Python versions import eagerly; third-party modules
retain their own behavior.

## Packaging

Nab uses `packaging` 26.4 or newer for versions, requirements, tags and markers.
`MarkerSet.from_marker` accepts marker text or a `packaging.markers.Marker`.

The provider owns dependency classification by environment and extra; the project reuses it to check
saved pins. CI tests the provider with only its declared internal dependencies installed.
