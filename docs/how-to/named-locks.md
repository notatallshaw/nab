# Create named locks

To give CI its own lock, add a plan to `pyproject.toml`. This example includes the project's runtime
dependencies and its existing `test` group.

```toml
[tool.nab.plans.ci]
groups = ["test"]
```

```bash
nab lock --plan ci
python -m pip install -r pylock.ci.toml
```

Add another plan for a different selection. For example, lock the build requirements on their own:

```toml
[tool.nab.plans.build]
build-requirements = true
```

Run `nab lock --all-plans` to write both files. In CI, run `nab lock --all-plans --locked` to check
them. See [plan settings](../reference/lock-plans.md) to choose a format, change the target or
include requirements from another project.
