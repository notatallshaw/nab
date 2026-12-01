# nab

Nab locks Python dependencies for the Python versions and platforms you support. An installer such
as pip reads the lock and installs the packages for its environment.

[Make your first universal lock](tutorial/getting-started.md) walks through a project that runs on
Linux and macOS. Nab runs on CPython 3.10 and newer. The tool and its multi-target locking support
are experimental.

## Work on a project

[Browse all guides](how-to/index.md) or start with a common task:

- [Choose dependencies, extras and groups](how-to/choose-dependencies.md) and
  [select target environments](how-to/lock-multiple-environments.md).
- [Use another package index](how-to/multi-index.md), [lock a workspace](how-to/workspaces.md) or
  [find a guide for another source](how-to/index.md#use-other-package-sources).
- [Install or update a lock](how-to/use-the-lock.md),
  [save a named selection](reference/lock-plans.md) or [lock a script](how-to/scripts.md).

## Look up a setting or result

- [Configuration settings](reference/configuration.md) lists project keys, values and flags.
  [Configuration sources](reference/configuration-sources.md) explains which value wins.
- [CLI reference](reference/cli.md) covers commands and exit codes.
  [Output formats](reference/formats.md) lists filenames and the fields each format records.
- [What nab locks](explanation/locking.md) explains how nab chooses targets and versions.
  [Resolution failures](reference/diagnostics.md) helps interpret a failed lock.

## Use nab as a library

See [the package map](explanation/packages.md) to choose a library, or follow the
[resolver example](how-to/embed-the-resolver.md) to use your own provider.
