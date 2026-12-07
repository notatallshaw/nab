# Read dependency inputs from source projects

Use a [named lock plan](../reference/lock-plans.md) to include requirements from another project's
checkout or a hash-pinned archive. Install the source project's distribution separately if your
tools import it.

## Import a dependency group

Declare a source and select its `test` group alongside the consuming project's `tools` group.

```toml
[tool.nab.input-sources.shared]
path = "../shared-tools"

[tool.nab.plans.checks]
groups = ["tools"]
inputs.shared = { groups = ["test"] }
```

Run `nab lock --plan checks` to write `pylock.checks.toml`. A relative source `path` starts beside
the consuming project's `pyproject.toml`.

## Choose declarations from the source

- An empty selection imports runtime dependencies.
- `groups` and `extras` select only those group or extra requirements.
- `build-requirements = true` selects static backend requirements.
- `dependencies = true` includes runtime dependencies alongside other selections.
- `requirements-files` reads requirements from files relative to the source root.

Combine selections in one input. To select several projects from one source tree, use a `projects`
array with a source-relative `path` and selections for each project. When selected projects refer to
one another, nab expands their selected extras locally. Supply compatible project versions.

Runtime dependencies and optional dependencies must be static when selected. A group-only input
needs only `[dependency-groups]`. A requirements-file input needs only the selected files.

Requirements files accept PEP 508 requirements, comments, and relative `-r` or `--requirement`
includes. A `#` at the start of a line or after whitespace starts a comment. URL fragments such as
`#sha256=…` stay part of the requirement. Declare a source policy in the consuming project for local
direct references.

## Use a pinned archive

Set `url` and `sha256` in the source table in place of `path`. Nab verifies the archive's SHA-256
before reading declarations. A single enclosing directory becomes the source root. Nab reads the
selected files as data and caches their declarations.

Run the plan online once to populate the cache. Use `nab lock --plan checks --locked --offline` to
check the saved lock against cached declarations. An offline check fails if a declaration is missing
from the cache.

## Read inputs from Python

The experimental `nab-project` API reads the same declarations. Supply a `fetch` callback that
applies your HTTP policy and returns the archive bytes.

```python
from collections.abc import Callable
from pathlib import Path

from nab_project.project_input.sources import DependencySourceReader


def read_group_requirements(
    url: str,
    sha256: str,
    groups: list[str],
    cache: Path,
    fetch: Callable[[str], bytes],
    *,
    offline: bool = False,
) -> list[str]:
    sources = DependencySourceReader(Path.cwd(), cache, fetch, offline=offline)
    return sources.requirements({"url": url, "sha256": sha256}, {"groups": groups})
```
