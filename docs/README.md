# nab

Nab locks Python dependencies for the Python versions and platforms you support. An installer such
as pip reads the lock and installs the packages for its environment.

For example, add this to a project's `pyproject.toml`:

```toml
[tool.nab.matrix]
python = ">=3.12,<3.16"
platforms = ["linux_x86_64", "macos_arm64"]
```

Run `nab lock` to write one `pylock.toml` for CPython 3.12 through 3.15 on Linux x86-64 and Apple
Silicon macOS. [Make your first universal lock](tutorial/getting-started.md) shows the complete
project and how to install from its lock.

Nab runs on CPython 3.10 and newer. The tool and its multi-target locking support are experimental.

## Work on a project

- [Choose dependencies, extras and groups](how-to/choose-dependencies.md) and
  [select target environments](how-to/lock-multiple-environments.md).
- [Use another package index](how-to/multi-index.md), [lock a workspace](how-to/workspaces.md) or
  [find a guide for another source](how-to/index.md#use-other-package-sources).
- [Install or update a lock](how-to/use-the-lock.md),
  [save a named selection](reference/lock-plans.md) or [lock a script](how-to/scripts.md).

[Browse all guides](how-to/index.md).

## Look up a setting or result

- [Configuration settings](reference/configuration.md) lists project keys, values and flags.
  [Configuration sources](reference/configuration-sources.md) explains which value wins.
- [CLI reference](reference/cli.md) covers commands and exit codes.
  [Output formats](reference/formats.md) lists filenames and the fields each format records.
- [What nab locks](explanation/locking.md) explains how nab chooses targets and versions.
  [Resolution failures](reference/diagnostics.md) helps interpret a failed lock.

## Use nab as a library

See [the package map](explanation/packages.md) to choose a library, or follow the
[resolver example](how-to/embed-the-resolver.md) to use your own provider. If your installer already
finds wheels and source distributions, [resolve those files](how-to/resolve-package-files.md).
