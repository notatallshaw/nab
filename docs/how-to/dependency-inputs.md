# Read dependency inputs from source projects

The experimental `nab-project` API reads dependency declarations from local trees or source
archives. Use it to share dependency groups, collect requirements for optional features, or combine
static build requirements with other tools. Multiple projects can share one source tree; references
between them expand selected extras instead of pulling another copy from an index.

```python
from collections.abc import Callable
from pathlib import Path

from nab_project.dependency_sources import DependencySourceReader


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

The caller's `fetch` function owns HTTP policy and returns the archive bytes. Downloads are checked
against their declared SHA-256 hashes before any declarations are cached. The reader reuses those
declarations offline without storing or extracting the whole source tree. Imported configuration and
build backends are not executed.

A single enclosing directory becomes the archive's source root. File and project paths are relative
to that root.

Use `path` instead of `url` and `sha256` for a local tree. For a single project, put the selection
fields directly in the second argument. Use `projects` for several projects in one tree. Each entry
accepts a source-relative `path` and selects requirements:

- With no category selected, import runtime dependencies.
- `groups` and `extras` select only those group or extra requirements.
- `build-requirements = true` selects static backend requirements.
- `dependencies = true` includes runtime dependencies alongside other selections.

These categories can be combined. A group-only entry needs no `[project]` table and does not read
runtime or build metadata. A requirements-file input needs no project entry or `pyproject.toml`.

Use `requirements-files` for packages to install and `constraint-files` for version bounds. Both
accept source-relative paths. Inside either file, `-r` or `--requirement` includes roots and `-c` or
`--constraint` includes bounds. For example, if `requirements.txt` requests `pytest` and includes
`-c constraints.txt`, a bound on `pluggy` limits pytest's dependency. A bound on an unrelated
package adds nothing to the installation.

Use `reader.declarations(source, selection)` to read both its `requirements` and `constraints`. The
roots-only `reader.requirements()` reports an error if it encounters a constraint it cannot return.
URL fragments such as `#sha256=…` stay part of the requirement. A leading `#` or whitespace followed
by `#` starts a comment. Other pip options are unsupported. Local direct references need an explicit
source policy in the consuming project.

A selected dependency list must be static. This also applies when a requirement selects an extra
from another supplied project. Groups and build requirements can be read independently of dynamic
runtime or optional dependencies.

Inputs contribute requirements rather than adding the source projects themselves as install
candidates. When runtime dependencies or extras are selected, references among the selected source
projects expand their extras instead of requesting indexed releases. The caller supplies those
projects and checks their version compatibility.
