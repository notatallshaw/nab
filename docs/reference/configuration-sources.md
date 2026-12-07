<a name="layered-configuration-sources"></a>

# Configuration sources

A setting's scope determines where Nab reads it:

- **Project settings.** Project policy and target declarations, such as `dist-policy`,
  `metadata-policy` and `matrix`. Use project files, named `--project-*` flags and
  `--setting project.KEY=TOML`.
- **User settings.** Transport/cache controls and workflow defaults, including format, selections
  and `lock-policy`. Use system, user or project `nab.toml`, `NAB_*` variables, named flags and
  `--setting user.KEY=TOML`.

`pyproject.toml` accepts project settings under `[tool.nab]`. Standalone `nab.toml` files use keys
at the top level. For example, a user file can set machine and workflow defaults:

```toml
# ~/.config/nab/nab.toml
offline = true
cache-dir = "/fast/disk/nab-cache"
lock-policy = "resolve"
```

With `--script`, project settings come from the script's inline `[tool.nab]` and a `nab.toml` beside
the script. See [Lock a Python script](../how-to/scripts.md) for the permitted settings.

A `nab.toml` beside the input can set project options too:

```toml
constraints = ["urllib3<2"]

[[indexes]]
name = "internal"
url = "https://pypi.example.com/simple/"
```

## Precedence

For sources allowed by a setting's scope, precedence increases from left to right:

```text
default -> system file -> user file -> project or script files -> environment -> CLI
```

Nab uses the whole value from the highest-precedence source. Lists and tables are replaced, not
merged. Passing `--project-constraint` twice replaces the file's constraints with those two values.

The input's `[tool.nab]` and adjacent `nab.toml` share one rank. A key set in both must have
identical whole values. Different lists or different subkeys of an `environment` table are errors
naming both files.

## File locations

Nab reads the system file at `/etc/nab/nab.toml`. If `XDG_CONFIG_HOME` is an absolute path, the user
file is `$XDG_CONFIG_HOME/nab/nab.toml`. Otherwise Nab reads `~/.config/nab/nab.toml`.

Directory-level `nab.toml` discovery uses the directory containing `pyproject.toml` or, with
`--script`, the script's directory. It does not search parent directories.

Configuration discovery is limited to Nab's files, its table in the project,
and its environment variables. To reuse another tool's settings in a native
lock, enable the import for [uv's package choices](formats.md#import-uvs-package-choices)
or [PDM or Poetry settings](formats.md#import-pdm-or-poetry-settings).

## Environment variables

Only user settings have `NAB_*` bindings:

Boolean variables accept `1`, `0`, `true` and `false`. For a list of names, use a TOML array such as
`["dev"]`.

### Network, cache and lock defaults

| Environment variable and key               | Value                                         |
| ------------------------------------------ | --------------------------------------------- |
| `NAB_OFFLINE`<br>`offline`                 | `0` or `1`                                    |
| `NAB_CACHE_DIR`<br>`cache-dir`             | Cache path                                    |
| `NAB_HTTP_BACKEND`<br>`http-backend`       | `urllib3`, `httpx` or `httpx2`                |
| `NAB_LOCK_POLICY`<br>`lock-policy`         | `resolve`, `prefer-existing` or `reuse`       |
| `NAB_MAX_CONCURRENCY`<br>`max-concurrency` | Positive integer                              |
| `NAB_FORMAT`<br>`format`                   | Any [lock output format](formats.md#--format) |
| `NAB_CACHE`<br>`cache`                     | `0` or `1`                                    |
| `NAB_PLAN`<br>`plan`                       | Name of a declared lock plan, such as `ci`    |

### Dependency selection

| Environment variable and key                       | Value      |
| -------------------------------------------------- | ---------- |
| `NAB_GROUPS`<br>`groups`                           | Name list  |
| `NAB_ALL_GROUPS`<br>`all-groups`                   | `0` or `1` |
| `NAB_EXTRAS`<br>`extras`                           | Name list  |
| `NAB_ALL_EXTRAS`<br>`all-extras`                   | `0` or `1` |
| `NAB_WORKSPACE_DISCOVERY`<br>`workspace-discovery` | `0` or `1` |
| `NAB_BUILD_REQUIREMENTS`<br>`build-requirements`   | `0` or `1` |
| `NAB_NO_EMIT_WORKSPACE`<br>`no-emit-workspace`     | `0` or `1` |

Unknown `NAB_*` names produce a warning. `-qq` and `NAB_VERBOSITY=silent` suppress it.
`NAB_VERBOSITY` and `NAB_NO_PROGRESS` are [output settings](cli.md).

## CLI overrides

Every configuration key accepts a namespaced `--setting` assignment using its file value syntax:

```bash
# Use a private package index.
nab lock --setting \
  'project.indexes=[{name="internal",url="https://pypi.example.com/simple/"}]'

# Replace a package's dependency declarations.
nab lock --setting 'project.packages={example={dependencies=["requests>=2"]}}'

# Reuse a valid saved lock.
nab lock --setting 'user.lock-policy="reuse"'
```

`project` and `user` identify the setting's scope. Strings need TOML quotes; arrays and inline
tables use ordinary TOML syntax.

- Relative paths in `project.local-sources` and relative `file:` URLs in `project.indexes` start in
  the working directory. Workspace member paths, local `input-sources` paths and lock plan output
  paths start in the directory containing the project file.
- Assignments replace whole values. Repeating a key keeps its last value.
- Recorded overrides omit embedded URL credentials. Supply authentication separately.

The [project settings table](configuration.md#project-settings) lists the named flags. The
`--project-matrix-*` and `--project-environment-*` families change one table key and retain the
other file-supplied keys. A whole-value assignment cannot be combined with a dedicated flag for that
same key.

A project-scope override prints a notice and is recorded in the lock. The [CLI reference](cli.md)
lists the target-field flags; [Selecting what to lock](selection.md) covers groups, extras and
workspaces.

`--project-dist-policy` replaces the whole `dist-policy` value, including resetting
`trust-unverified-deps`. Use the file's table form to keep that flag. `--project-metadata-policy`
changes metadata selection independently.

## Inspecting settings

```bash
nab config list
nab config explain dist-policy
```

`nab config` reports values and their sources. It infers an omitted `mode` from the merged matrix
and labels it `inferred from matrix`.

`lock` and `download` also apply command-specific defaults: declared platforms default to
`build-policy = "never"`, and discovered workspace members become local sources.

## Settings and command actions

Persistent settings share file, environment and CLI handling. Input paths, output destinations and
one-run actions such as `--help`, `--locked`, `--reproduce` and `--upgrade` select a command or its
operation for that invocation. Output preferences retain their standard environment forms.
