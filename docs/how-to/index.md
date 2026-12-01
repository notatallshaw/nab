# Guides

Start with [your first universal lock](../tutorial/getting-started.md), then adapt it to your
project.

## Choose dependencies and targets

- [Select requirements, markers, extras and groups](choose-dependencies.md).
- [Lock a standalone Python script](scripts.md).
- [Change Python versions and platforms](lock-multiple-environments.md).
- [Lock incompatible extras and groups](../explanation/conflicts.md).
- [Check the lowest supported versions](choose-dependencies.md#check-the-lowest-supported-versions).

## Use other package sources

- [Configure package indexes](multi-index.md).
- [Use a local checkout](local-sources.md).
- [Pin a Git or Mercurial dependency](vcs.md).
- [Use a hash-pinned archive](archive-sources.md).
- [Lock a workspace](workspaces.md).

## Use and maintain a lock

- [Update one package or refresh a lock](maintain-a-lock.md).
- [Install with pip, uv, Poetry or PDM](use-the-lock.md).
- [Prepare an offline wheelhouse](use-the-lock.md#build-an-offline-wheelhouse).
- [Write requirements for each target](lock-multiple-environments.md#inspect-or-write-per-target-requirements).
- [Save several dependency selections as named locks](named-locks.md).
- [Choose wheels or allow a metadata build](choose-artifacts.md).
- [Keep lock generation repeatable](../reference/reproducibility.md).
- [Find where a setting came from](../reference/configuration.md#find-the-effective-value).
- [Check or clear cached files](../reference/cache.md#verifying-and-clearing).
- [Troubleshoot a failed resolve](../reference/diagnostics.md).

## Use nab in another tool

- [Embed the resolver](embed-the-resolver.md).
- [Read dependency inputs from source projects](dependency-inputs.md).
- [Compare and simplify marker sets](reason-about-markers.md).
- [Understand the packages and their APIs](../explanation/packages.md).

For installation options, see [Install nab](install.md). For flags and settings, use the
[CLI](../reference/cli.md) and [configuration reference](../reference/configuration.md).

```{toctree}
---
hidden:
---
install
choose-dependencies
scripts
lock-multiple-environments
multi-index
local-sources
vcs
archive-sources
workspaces
use-the-lock
maintain-a-lock
named-locks
choose-artifacts
embed-the-resolver
dependency-inputs
reason-about-markers
```
