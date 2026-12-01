# Use a local checkout as a source

Use a checkout to test a dependency before publishing it.

## Declaring a local source

Declare the dependency, then tell Nab where to find its checkout:

```toml
[project]
dependencies = ["my-fork"]

[[tool.nab.local-sources]]
name = "my-fork"
path = "../my-fork"
```

Nab resolves a relative `path` from the directory containing the project's `pyproject.toml`. The
checkout's project name must match the declared `name` after name normalization. The checkout
supplies the only candidate for that name, so its version must satisfy the project's requirements.

Run `nab lock` after editing the checkout. If its dependency metadata is dynamic, the checkout needs
[permission to run its build backend](../reference/build-policy.md#build-permissions). To install
the checkout in editable mode, set `editable = true` in its source entry.

## Use a package inside a monorepo

Point `path` at the checkout and `subdirectory` at the package containing `pyproject.toml`. For
example, to work on `my-fork` in a sibling repository:

```toml
[[tool.nab.local-sources]]
name = "my-fork"
path = "../libraries"
subdirectory = "packages/my-fork"
editable = true
```

Replace the previous source entry for `my-fork` with this one. Check which source declaration won
with `nab config get local-sources`, then run `nab lock`. For several projects maintained together,
[declare workspace members](workspaces.md) to discover their names from their project files.

## What nab records in the lock

The lock records the checkout's path with POSIX separators, relative to the lockfile's own
directory, so a committed lockfile keeps working on another machine as long as the checkout moves
with it. Nab records no artifact hash for the directory and skips it during `nab download`.

See [Portable paths](../reference/lockfile.md) for Windows paths on another drive and locks written
to standard output.
