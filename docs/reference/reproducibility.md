<a name="reproducibility"></a>

# Reproducible locks

Repeatable locking needs a fixed index view and a fixed search order:

- `[tool.nab].uploaded-prior-to` excludes distributions uploaded at or after its timestamp.
- `[tool.nab].decision-order = "stable"` prevents response timing and cache warmth from steering
  package order. See [Resolution settings](resolution-settings.md) for its cost.

## Fixed upload cutoffs

```toml
[tool.nab]
uploaded-prior-to = "2026-10-01T00:00:00Z"
decision-order = "stable"
```

With the index response held fixed, both settings reproduce the pin set. An absolute cutoff also
becomes the UTC `created-at`, so identical inputs produce identical lock bytes. `--upgrade` replaces
that timestamp with the run time.

The cutoff does not freeze an index. A later yank changes the listing, a deleted file is
unavailable, and nab trusts reported upload times. Files with no upload time are excluded, except
local `file://` and find-links artifacts, which remain eligible.

A resolve mixing those sources with an index is only partly time-bounded.

## Relative upload cutoffs

```toml
[tool.nab]
uploaded-prior-to = "P7D"
```

A relative `P<n>D` cutoff is measured from `created-at`. Re-locking reuses the existing lock's
timestamp; `--upgrade` moves the window. A first lock, stdout, requirements output, or a pylock
without `created-at` anchors to the run time.

## Replaying the command

A pylock's `[tool.nab].command-line` lists the arguments for regenerating that lock. Each named plan
records its own `--plan` selection. Replay the arguments from the directory where you first ran the
command so relative paths resolve in the same place. The new run also reads the current
configuration and environment.

## Checking the lock in CI

`nab lock --locked` checks current project inputs against the saved selections. New index releases
do not affect the check. Nab checks saved versions against changed bounds and verifies local
artifact hashes and static project metadata. Changes that need a new resolve, such as different
targets or dynamic metadata, require regenerating the lock. See
[Check or refresh a lock](../how-to/use-the-lock.md#check-or-refresh-a-lock).

To check whether a fresh resolve still produces the same result, use:

```bash
nab lock --reproduce
```

This can contact indexes and select newer releases. Use `decision-order = "stable"` to avoid
response timing changing the answer. Comparison ignores `[tool.nab]` data and writes nothing.

See [Lockfiles](lockfile.md) for the output formats.
