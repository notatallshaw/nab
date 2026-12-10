<a name="reproducibility"></a>

# Reproducible locks

Repeatable locking needs a fixed index view and a fixed search order:

- `[tool.nab].uploaded-prior-to` limits which uploads from HTTP indexes are eligible.
- `[tool.nab].decision-order = "stable"` prevents response timing and cache warmth from steering
  package order. See [Resolution settings](resolution-settings.md) for its cost.

## Fixed upload cutoffs

```toml
[tool.nab]
uploaded-prior-to = "2026-10-01T00:00:00Z"
decision-order = "stable"
```

With the index response held fixed, both settings reproduce the pin set. An absolute cutoff also
becomes the UTC `created-at`, so identical inputs produce identical lock bytes. With `--upgrade`,
the lock records the run time as `created-at` and still applies the absolute cutoff to uploads.

| File source                                                                | Effect of an upload cutoff                                                  |
| -------------------------------------------------------------------------- | --------------------------------------------------------------------------- |
| HTTP index                                                                 | The file must report a valid, timezone-aware upload time before the cutoff. |
| File on disk, including local `file://` indexes and find-links directories | The file stays eligible regardless of its reported upload time.             |

Nab relies on each index's current listing and reported upload times. A later yank or removal can
change the result.

## Relative upload cutoffs

```toml
[tool.nab]
uploaded-prior-to = "P7D"
```

A relative `P<n>D` cutoff is measured from `created-at`. Re-locking reuses the existing lock's
timestamp. `--upgrade` moves the window. Nab also uses the run time when writing a first lock,
printing to stdout, writing requirements or reading a lock without `created-at`.

## Replaying the command

The lock's `[tool.nab].command-line` lists the arguments for regenerating it. Each named plan
records its own `--plan` selection. Replay the arguments from the directory where you first ran the
command so relative paths resolve in the same place. The new run also reads the current
configuration and environment.

## Checking the lock in CI

Use the same format, targets, groups and extras that produced the lock.

| Command                | What it checks                                                                           |
| ---------------------- | ---------------------------------------------------------------------------------------- |
| `nab lock --locked`    | Whether saved selections still satisfy the project, including local hashes and metadata. |
| `nab lock --reproduce` | Whether solving again yields the same lock data.                                         |

Both commands leave the lock file unchanged. `--locked` skips package index queries, so changes to
index listings do not affect it. A plan that imports requirements from an archive still needs the
saved declarations or access to the pinned archive. Regenerate the lock if inputs need a new
resolve, such as when targets change or local metadata becomes dynamic.

`--reproduce` can contact indexes and select newer releases. Use `decision-order = "stable"` to
avoid response timing changing the answer. The comparison uses parsed lock data and ignores the
top-level `tool` table.

See [Check or refresh a lock](../how-to/use-the-lock.md#check-or-refresh-a-lock) for commands and
[Lockfiles](lockfile.md) for output formats.
