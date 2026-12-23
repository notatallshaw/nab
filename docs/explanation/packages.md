# Distribution responsibilities

Installing `nab` brings in the libraries used by the CLI. Libraries such as `nab-resolver` and
`nab-markersets` can also be installed on their own.

Library APIs can change between 0.0.x releases. Pin the version you tested when embedding a
component.

## Package responsibilities

| Distribution     | Responsibility                                                                                        | Direct nab dependencies                                    |
| ---------------- | ----------------------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| `nab-resolver`   | PubGrub solving over abstract versions and ranges                                                     | None                                                       |
| `nab-markersets` | Parsing and combining PEP 508 markers, with reusable conversions                                      | None                                                       |
| `nab-candidates` | Release and file searches, dependency tracking and yanked-file admission                              | resolver                                                   |
| `nab-provider`   | Target and tag compatibility, active requirements, metadata preparation and file selection            | candidates, index, markersets, resolver                    |
| `nab-index`      | Simple API, HTTP cache, wheel range reads, archives, repository clones and local indexes              | None                                                       |
| `nab-project`    | Fetch coordination, project inputs, PEP 517 builds, resolve orchestration, lock writing and downloads | candidates, markersets, provider, index, resolver          |
| `nab`            | Configuration, CLI commands and output                                                                | candidates, markersets, provider, index, project, resolver |

`nab-resolver` uses only the standard library. The other distributions use `packaging`. The base
index library works with local files or a caller's transport. The CLI and project library install
`nab-index[urllib3]` for urllib3 and truststore.

### Preparing project inputs

- The CLI selects the input format and applies configuration, including a script's inline
  `[tool.nab]`.
- `nab-project` reads project files and PEP 723 script metadata without importing the script. A
  script selected directly does not trigger workspace discovery.
- `nab-project` owns prepared declarations and validates their source inputs when a lock is reused.
  For dependency imports, it reads selected projects, groups, extras and static build requirements.
  Imported configuration and build backends are never executed.
- `nab-index` reads declaration files from archives without extracting a tree and stores them for
  offline use. `nab-provider` expands dependency references between the imported projects and keeps
  the conditions on their extras.
- `nab-project` combines the selected roots and checks conflicts.

### Writing a lock

The lock writers use the pins selected for each target. PEP 751, uv, Poetry and PDM share the code
that groups compatible pins and validates the resulting installation markers. Each writer adds its
format's fields. Requirements output lists each target's pins, with optional hashes for index
packages.

### Matrix ownership

```python
from nab_provider.targets.tags import PlatformSpec
from nab_provider.targets.matrix import Matrix, MatrixInclude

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

## Index and source interfaces

The project layer gives the provider a `FetchCoordinator` that implements the provider's `FetchPort`
interface. During resolution, requests travel through those roles in this order.

```text
Provider (nab-provider)
  │ requests listings and metadata through FetchPort
  ▼
FetchCoordinator (nab-project)
  │ fetches and caches data through index clients
  ▼
nab-index
```

Index configuration, file records and listing reports live in `nab_index.simple`. The index client
fills these records from remote and cached listings. The provider uses the same records with a
caller's fetch port and owns target compatibility and file selection.

`nab_index.metadata` separates metadata headers from the description and reads `Requires-Python` for
local files. `nab-provider` parses dependency declarations and decides whether the target Python
version meets the requirement.

VCS request parsing lives in `nab_index.vcs_request`. The provider checks source policy and hands a
materialization request to the fetch host. The project layer manages the source tree and metadata
build, using index code for repository and archive operations.

## Finding compatible files

| Library          | Work during candidate search                                                                                                              |
| ---------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `nab-provider`   | Supplies compatible files and active dependencies for the target Python, platform and extras. Applies native ordering and metadata rules. |
| `nab-candidates` | Checks release and file choices. Tracks the exact pin that can permit a yanked file.                                                      |
| `nab-resolver`   | Applies the ranges and learns which earlier choices must change when they conflict.                                                       |

The provider's listing filter supplies the evidence behind rejected-file diagnostics. During
look-ahead, the provider requests the next metadata batch before waiting for the current one.

The native provider and `PythonFileResolution` share the release scan. If the next source file needs
a build, a conflict from prepared metadata can let the solver revisit an earlier choice first. The
catalogue decides which files can be prepared early.

Nab's fallback starts with exact files. A checkpoint or a different yanked release can trigger a
trial of non-yanked releases. For the phase order and checkpoint budget, see
[native fallback after a yanked file](provider-integration.md#native-fallback-after-a-yanked-file).

An installer with its own finder can use the same solver with
[its own catalogue](../how-to/resolve-package-files.md).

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
each cause. A library can call `nab_resolver.diagnostics.error_message(error).render(verbose=True)`
to include detailed evidence. Pass a shared `seen` set to `render` to show each suggestion once
across several errors.

For prefetch controls, saved-version preferences and an offline provider example, see
[using the provider and fetch coordinator](provider-integration.md).

## Python 3.15 imports

```python
__lazy_modules__ = ("nab_provider.targets.matrix",)

from nab_provider.targets.matrix import Matrix
```

Nab uses [explicit lazy-import declarations](https://peps.python.org/pep-0810/#semantics) on Python
3.15, including direct library imports. Earlier Python versions import eagerly; third-party modules
retain their own behavior.

## Packaging

Nab uses `packaging` 26.4 or newer for versions, requirements, tags and markers.
`MarkerSet.from_marker` accepts marker text or a `packaging.markers.Marker`.

The provider owns dependency classification by environment and extra; the project reuses it to check
saved pins. CI tests the provider with only its declared internal dependencies installed.
