# Lock policies

Suppose your project requires `demo>=1`, the lock pins 1.0, and 2.0 is now on the index.

| Policy              | What the next lock does                                                                                  |
| ------------------- | -------------------------------------------------------------------------------------------------------- |
| `resolve` (default) | Starts fresh. With the default version ordering, nab chooses 2.0 if it fits.                             |
| `prefer-existing`   | Checks current index records and keeps 1.0 if its files and dependencies still fit.                      |
| `reuse`             | Keeps the saved file if the current project still allows it. If the check fails, uses `prefer-existing`. |

If an existing version no longer fits under `prefer-existing`, nab looks for a replacement while
preferring the saved versions of other packages. Without a usable file or cached result, nab starts
a fresh resolve.

## Set the policy

For a single run, use `nab lock --lock-policy prefer-existing`. To make that the project default,
add this to `nab.toml` beside `pyproject.toml`:

```toml
lock-policy = "prefer-existing"
```

You can also set the policy in your user or system `nab.toml`. The `NAB_LOCK_POLICY` environment
variable overrides the file setting, and the command-line flag overrides both. See
[Configuration sources](configuration-sources.md).

## When can nab reuse the lockfile?

You can change a version bound and still reuse the file. For example, narrowing `demo>=1` to
`demo>=1,<2` still allows the locked version, 1.0. Reusing the lockfile preserves its timestamp.

Nab can reuse locks for projects and scripts whose packages come from HTTP or HTTPS indexes. File
indexes, local dependencies, workspace members, VCS sources and direct archives require a new
resolve. Reuse checks the project against saved pins without checking indexes for yanks, removals or
new metadata. Use `prefer-existing` to check current index records.

### Restoring a missing lockfile

For a project using `http-backend = "httpx2"`, `reuse` can restore a missing default `pylock.toml`
from the disk cache. The earlier resolve must have run online with the same policy and read its
index records from cache without fetching or building packages. Nab verifies the project inputs,
targets, installed resolver code and freshness of the records before writing the lock with the
current timestamp. `nab cache clear all` removes these saved results.

## Related options

Both `prefer-existing` and `reuse` require `resolution = "highest"` and pylock, uv, Poetry or PDM
output to disk. To check the lockfile in CI, run
[`nab lock --locked`](reproducibility.md#checking-the-lock-in-ci) with the default `resolve` policy.
You can use `--reproduce` with `resolve` or `prefer-existing`.

Use [`--upgrade-package NAME`](cli.md#--upgrade-package-name) to update one package while keeping
other locked versions where possible. With `reuse`, `--upgrade` checks current records using saved
version preferences and resets the timestamp for a relative upload cutoff.
