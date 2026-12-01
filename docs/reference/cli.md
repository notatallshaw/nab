# CLI

nab resolves Python dependencies, writes locks, and downloads artifacts. It does not install
packages.

## Usage

```text
nab lock [OPTIONS] [PATH]
nab download [OPTIONS] [PATH]
nab config [OPTIONS] {list|get|explain} [KEY]
nab cache [OPTIONS] {dir|verify|clear} [KIND]
```

`PATH` defaults to `pyproject.toml`. `config get` and `config explain` require a `KEY`. Run
`nab COMMAND --help` for the full option list. Global flags work before or after the command name.
Use `--` before a path beginning with `-`.

## `nab lock`

Resolve dependencies and write a lockfile or requirements file.

### `--format FORMAT`

Choose an [output format](formats.md#--format). The default is `pylock`.

### `--output PATH`

Write to `PATH`, or stdout with `-`. See
[default filenames and output templates](formats.md#--output).

### Lock plans

Use `--plan NAME` to write one [named lock](lock-plans.md) or `--all-plans` to write every plan.

### `--locked`

Check the saved solution without resolving or writing. New releases do not invalidate it. Exit `1`
if the lock is missing or cannot satisfy or verify the current inputs. Use a saved pylock, uv,
Poetry or PDM file. This check cannot combine with `--upgrade` or `--reproduce`. See
[Checking a lock](reproducibility.md#checking-the-lock-in-ci).

### `--reproduce`

Resolve afresh and compare with the saved lock without writing. Exit `1` if the result differs. Use
stable decision order when comparing resolves. Use a saved pylock, uv, Poetry or PDM file.

### `--upgrade`

Reset a relative upload cutoff (`P<n>D`) to the current time instead of reusing the existing lock's
timestamp.

### `--upgrade-package NAME`

Resolve the named package without its saved version preference, while preferring saved versions for
other packages. Repeat the flag for multiple names. This uses the `prefer-existing` lock policy for
the run. Requirements and source policies still apply, and resolving the named packages may require
changing other versions. With no saved lock, nab resolves afresh.

Add `--upgrade` to move a relative upload cutoff forward. Selective upgrades require highest
resolution and a saved project lockfile. Use `--locked` and `--reproduce` in separate invocations.

### `--lock-policy {resolve,prefer-existing,reuse}`

Choose how `nab lock` uses an existing lockfile. See [Lock policies](lock-policy.md) for examples.
The default is `resolve`.

### `--build-requirements`

Lock `[build-system].requires` instead of project dependencies. Defaults to `pylock.build.toml` or
`build-requirements.txt`. Cannot be combined with group or extra selection. See
[Build requirements](selection.md#build-requirements).

### `--no-emit-workspace`

Omit workspace members from the output while still using them during resolution. Install those
members separately. See [Workspace flags](selection.md#workspace-flags).

## `nab download`

Resolve dependencies again and download their artifacts. This does not read an existing lock. Files
with matching hashes are kept; local and VCS packages are skipped.

### `--output DIR`

Download into `DIR`. Default: `wheels/`. Multi-target resolves download every target's artifacts.

### `--max-concurrency N`

Allow up to `N` simultaneous HTTP fetches. Default: `8`; minimum: `1`. Accepted by `download` and
`config`. For `lock`, set `max-concurrency` in a configuration file or use `NAB_MAX_CONCURRENCY`.

## Selection options

These options apply to `lock` and `download`. See [Selecting what to lock](selection.md) for
conflicts and workspaces.

### `--python VERSION`

Resolve for this Python version instead of the running interpreter. Does not change a configured
environment's platform. For a matrix, including a singleton, use `--project-matrix-python` instead.
Cannot be combined with `--project-environment-python`.

### `--groups NAME...`, `--all-groups`

Include named dependency groups, or every declared group.

### `--extras NAME...`, `--all-extras`

Include named project extras, or every declared extra.

### `--workspace-discovery`, `--no-workspace-discovery`

Find and use workspace members during resolution. Enabled by default.

## Cache and network options

`lock`, `download`, and `config` accept these settings; `cache` also accepts `--cache-dir`.
Configuration files and environment variables can supply their defaults.

### `--cache-dir PATH`

Use this cache directory. Default: `$XDG_CACHE_HOME/nab` or `~/.cache/nab`. Environment variable:
`NAB_CACHE_DIR`. See [Caching](cache.md).

### `--offline [True|False|None]`, `--no-offline`

Disable network access and use cached or local data only. Use `--no-offline` or `--offline False` to
override an offline setting. Environment variable: `NAB_OFFLINE`.

### `--http-backend {urllib3,httpx,httpx2}`

Select the HTTP transport. Default: `urllib3`. The other backends require their
[installation extras](../how-to/install.md). Environment variable: `NAB_HTTP_BACKEND`.

### `--cache`, `--no-cache`

Enable or disable cache reads and writes for `lock` and `download`. Enabled by default. With
`--no-cache --offline`, all inputs must be local and builds must need no installation step.

## Script input

Use `--script PATH` with `lock`, `download` or `config` to read a
[Python script](../how-to/scripts.md).

## Project overrides

These flags override `[tool.nab]` settings for one `lock`, `download`, or `config` invocation.
Scalar and list flags replace the configured value; matrix and environment flags replace only their
named key.

The [project settings table](configuration.md#project-settings) lists the flags for whole settings
and their accepted values. Use [`--setting`](configuration-sources.md#cli-overrides) for a
namespaced TOML assignment. The flags below change individual fields in a target declaration.

| Flag                                   | Value                                                    | Setting                                               |
| -------------------------------------- | -------------------------------------------------------- | ----------------------------------------------------- |
| `--project-matrix-python`              | Python version specifier                                 | [`matrix.python`](target-matrix.md)                   |
| `--project-matrix-platforms`           | [Platform IDs and tag settings](platform-tags.md)        | [`matrix.platforms`](target-matrix.md)                |
| `--project-matrix-implementations`     | `cpython`, `pypy`, or both                               | [`matrix.implementations`](target-matrix.md)          |
| `--project-matrix-free-threaded`       | `false`, `true`, or both                                 | [`matrix.free-threaded`](target-matrix.md)            |
| `--project-matrix-python-order`        | `asc`, `desc`                                            | [`matrix.python-order`](target-matrix.md)             |
| `--project-matrix-python-patches`      | One or more `MINOR=FULL` pairs                           | [`matrix.python-patches`](target-matrix.md)           |
| `--project-environment-python`         | Python version                                           | [`environment.python`](target-environment.md)         |
| `--project-environment-platform`       | One [platform ID and its tag settings](platform-tags.md) | [`environment.platform`](target-environment.md)       |
| `--project-environment-implementation` | `cpython`, `pypy`                                        | [`environment.implementation`](target-environment.md) |

For a boolean project flag, pass `True`, `False` or `None`. The flag alone enables the setting. For
example, `--no-project-allow-zip-sdists` disables ZIP sdists.

## `nab config`

Inspect effective settings and their sources without changing them.

| Action        | Output                                      |
| ------------- | ------------------------------------------- |
| `list`        | Every effective setting and its source      |
| `get KEY`     | One effective value                         |
| `explain KEY` | The value and the sources considered for it |

### `--path PATH`

Read configuration for this project file. Default: `pyproject.toml`.

### `--include-rejected`

Continue past unknown or disallowed settings. `list` shows all rejected sources; `explain` shows
those for its key. `get` still prints only the value. Use `list` to inspect unknown keys.

## `nab cache`

Inspect or clear the [on-disk cache](cache.md).

| Action         | Result                                                                                    |
| -------------- | ----------------------------------------------------------------------------------------- |
| `dir`          | Print the cache directory, even if it does not exist.                                     |
| `verify`       | Report corrupt records. Exit `1` if any are found.                                        |
| `clear [KIND]` | Remove one [cache kind](cache.md#verifying-and-clearing), or the entire cache if omitted. |

## Global flags

<!-- generated by tasks/gen_cli.py --write from nab/_cli/definition/options.py; do not edit -->

- `-v`, `--verbose`: raise verbosity; -v adds INFO records, -vv adds DEBUG
- `-q`, `--quiet`: lower verbosity; -q drops the summary and notes, -qq keeps errors alone
- `--color`: when to colour nab's output
- `--no-color`: shorthand for --color never
- `--no-progress`: suppress the live progress line
- `-V`, `--version`: print the version and exit
- `-h`, `--help`: print this help and exit

<!-- /generated -->

## Output control

At `-vv`, successful resolves show dependency requirements on stderr, including which parent extras
contributed them.

| `--color`        | Effect                                                                      |
| ---------------- | --------------------------------------------------------------------------- |
| `auto` (default) | Decide separately for stdout and stderr using the terminal and environment. |
| `always`         | Emit colour on both streams.                                                |
| `never`          | Disable colour on both streams.                                             |

Verbose and quiet flags combine as the number of `-v` flags minus `-q` flags. Progress appears on
stderr only at normal verbosity in a terminal:

```
⠹ Resolving... 12 fetched, 5 pinned
```

Requested output goes to stdout; diagnostics and status go to stderr. See
[Resolution failures](diagnostics.md) for verbose failure reports.

## Environment variables

- `NAB_VERBOSITY`: default level (`silent`, `quiet`, `normal`, `verbose`, or `debug`). Explicit `-v`
  or `-q` overrides it; help and version ignore it.
- `NAB_NO_PROGRESS`: a non-empty value disables progress.
- `NO_COLOR`: a non-empty value disables automatic colour.
- `FORCE_COLOR`: a non-empty value, including `0`, forces automatic colour unless `NO_COLOR` is set.
- `TERM=dumb`: disables automatic colour unless `FORCE_COLOR` is set.
- `XDG_CACHE_HOME`: default cache base directory; relative paths are ignored.
- `XDG_CONFIG_HOME`: default configuration base directory; relative paths are ignored.

See [Configuration sources](configuration-sources.md#configuration-sources) for `nab.toml` locations
and other `NAB_*` variables.

## Exit codes

- Success: `0`.
- Failed command or lock check, including invalid lock output filenames and unsupported `--locked`
  output combinations: `1`.
- Argument parsing or global output-control errors: `2`.
- Lost output through writing, flushing, or a closed stream: `120`.
- Interrupted with Ctrl-C: `130`.
