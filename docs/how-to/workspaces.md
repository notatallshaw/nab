# Lock a workspace

> [!WARNING]
> Workspace support is experimental. Discovery rules and member validation may change.

A workspace supplies local projects to the resolver. When a dependency has the same canonical name
as a workspace member, Nab prefers the member's directory over the configured package indexes.

## Declaring a workspace

The workspace root carries a `[tool.nab.workspace]` table:

```toml
# /repo/pyproject.toml
[tool.nab.workspace]
members = [
    "packages/core",
    "packages/extras",
    "tools/cli",
]
```

`workspace` is a project-scope key like any other, so the same table can be written at the top level
of the project-directory `nab.toml` instead:

```toml
# /repo/nab.toml
[workspace]
members = ["packages/core", "packages/extras", "tools/cli"]
```

List each member's directory in `members`. Relative paths start at the workspace root. Nab rejects
globs such as `packages/*`.

Every listed member must contain a `pyproject.toml` with a `[project].name`. Two members cannot
share the same canonical name (`Foo_Bar` and `foo-bar` collide). Nab reports a missing or duplicate
name when reading the workspace configuration.

## How discovery works

The project being locked declares the workspace, in either of its two config files, and its
`members` are read relative to that project's directory. That is the path `nab lock` takes at a
workspace root.

When `nab lock <member>/pyproject.toml` is invoked and the member declares no workspace of its own,
nab walks upwards from the member's directory for the first ancestor that declares one, in either
file: `[tool.nab.workspace]` in its `pyproject.toml`, or `[workspace]` in its `nab.toml`. Nab checks
`pyproject.toml` first and skips directories and named pipes during this search. If the project file
is a symlink, the search starts in the directory containing the link.

A project anywhere under the root can use the workspace's local packages, even if that project is
absent from `members`. To resolve an example against its own sources and indexes, turn off workspace
discovery for that lock.

```bash
nab lock examples/demo/pyproject.toml --no-workspace-discovery
```

Explicit `[[tool.nab.local-sources]]` entries in the example project still apply.

## Lock a uv workspace without a root project

To lock a uv workspace whose root has no `[project]` table, declare its members in nab's workspace
settings and select the root dependency groups you want. For example, run
`nab lock --format uv --groups docs`. The lock includes the declared workspace members and that root
group. Use `uv sync --frozen --only-group docs` to install the group's dependencies.

Nab writes an editable source for each member that declares a build system and a virtual source for
each other member. Override that choice by listing the member's package name in
[`[tool.nab.uv-packages]`](../reference/formats.md#choose-which-local-packages-uv-installs). If uv
already declares package choices in the members' project files, use
[`import-uv-packages`](../reference/formats.md#import-uvs-package-choices) to reuse them. When uv
syncs the generated lock, it installs a virtual member's dependencies and skips installing the
member itself.

## Members lock as editable installs

Each member is recorded as an editable install by default, matching uv. Its pin renders as a PEP 660
editable entry: `editable = true` in `pylock.toml`, and `-e file://...` in the two requirements
formats.

An explicit `[[tool.nab.local-sources]]` entry defaults the other way, non-editable, and becomes
editable only when its `editable` key is set to `true`.

## Interaction with `[[tool.nab.local-sources]]`

Explicit `[[tool.nab.local-sources]]` entries always win. When a workspace-discovered member shares
a canonical name with an explicit entry, the discovered entry is dropped and the override is logged
at INFO so it can be audited. Use this to point a workspace member at a checkout outside the tree
without removing it from the `members` list.

## Build policy

Workspace members frequently declare `dynamic = ["version"]` or similar, which nab can only read by
running the PEP 517 local backend. The default `build-policy` is `build-local`, so that build runs
without any extra configuration.

A workspace does not raise the policy. Under `build-policy = "never"` a member with dynamic metadata
and no static fallback cannot be read, and the lock fails naming it. Give every member static
metadata to lock a workspace with no backend invocations.

## Scope of `[tool.nab]` keys

Only the discovered workspace members flow from an ancestor root; nab adds them to the locked
project's `local-sources`. Every other `[tool.nab]` setting stays local to the pyproject being
locked. Thus `nab lock packages/core/pyproject.toml` ignores the root's settings.

Declare conflicts and default-groups on each member that needs them. The same applies to
constraints: a root-level constraint table does not constrain a member resolve.

`base-group` follows the same rule. It names the locked project's own dependencies and everything
they pull in, including workspace members and other local sources. A project with no dependencies
has nothing to name.

## Example layout

```
/repo
├── pyproject.toml          # carries [tool.nab.workspace]
├── packages/
│   ├── core/
│   │   ├── pyproject.toml  # [project].name = "myorg-core"
│   │   └── src/...
│   └── extras/
│       ├── pyproject.toml  # [project].name = "myorg-extras"
│       └── src/...
└── tools/
    └── cli/
        ├── pyproject.toml  # [project].name = "myorg-cli"
        └── src/...
```

```toml
# /repo/pyproject.toml
[project]
name = "myorg"
version = "0.1.0"
requires-python = ">=3.10"
dependencies = [
    "myorg-core",
    "myorg-extras",
    "myorg-cli",
]

[tool.nab.workspace]
members = [
    "packages/core",
    "packages/extras",
    "tools/cli",
]
```

`nab lock /repo/pyproject.toml` resolves the three workspace dependencies against the in-tree
directories rather than fetching them from PyPI. Transitive dependencies of each member are still
resolved through the configured indexes.

## Depending on an unreleased workspace member

By default a member's version must satisfy the requirements on it. If its checkout already contains
a change that will ship in the next release, replace its path string in `members` with a table that
sets `ignore-version-bounds = true`.

```toml
[tool.nab.workspace]
members = [
    "packages/sql",
    { path = "packages/google", ignore-version-bounds = true },
]
```

This works in `[workspace]` in `nab.toml` too. Nab reads the package name from the member's
`pyproject.toml`. A path string or a table with the flag omitted or set to `false` keeps strict
version checks.

Suppose SQL's `google` extra requires `google-provider>=23.1` and `packages/google` still declares
`23.0`. When locking the workspace or SQL itself, nab can use the editable Google checkout at
`23.0`. The published requirement stays in SQL's `pyproject.toml`. Extras, environment markers and
`Requires-Python` still apply.

The flag applies to requirements on that checkout declared by the workspace root or a member,
including runtime dependencies, extras and dependency groups. Requirements from index packages,
imported inputs, build requirements and explicit project constraints keep their bounds. An explicit
local source for the same package takes precedence over the workspace member.
