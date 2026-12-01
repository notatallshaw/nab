# nab

Nab resolves Python dependencies and writes lockfiles. One lock can cover several Python versions
and platforms. An installer such as pip selects the dependencies for its environment.

- **New to nab?** [Make your first universal lock](tutorial/getting-started.md).
- **Working on a project?** [Find a guide](how-to/index.md) for choosing dependencies, declaring
  sources, updating a lock or installing it.
- **Looking up an option?** See the [CLI](reference/cli.md) or
  [configuration settings](reference/configuration.md).
- **Trying to understand a result?** Read
  [how nab chooses targets and versions](explanation/locking.md) or
  [diagnose a failed resolve](reference/diagnostics.md).

Nab runs on CPython 3.10 and newer. The tool and its multi-target locking support are experimental.
If you [embed nab](explanation/packages.md), pin the version your tool supports.

```{toctree}
---
maxdepth: 1
caption: Start here
---
tutorial/getting-started
how-to/index
```

```{toctree}
---
maxdepth: 1
caption: Reference
---
reference/cli
reference/selection
reference/lock-plans
reference/yanking
reference/formats
reference/diagnostics
reference/configuration
reference/lockfile
reference/build-policy
reference/cache
```

```{toctree}
---
maxdepth: 1
caption: Explanation
---
explanation/locking
explanation/universal
explanation/conflicts
explanation/packages
```

```{toctree}
---
maxdepth: 1
caption: Project
---
contributing
```
