# Check or refresh a lock

Run these commands from the project directory. They use `pylock.toml` by default. For a uv, Poetry
or PDM lock written by nab, pass its [format](../reference/formats.md#--format) each time.

| Task                                                             | Command                                  |
| ---------------------------------------------------------------- | ---------------------------------------- |
| Check the committed solution in CI without changing it           | `nab lock --locked`                      |
| Resolve again and check that the result matches                  | `nab lock --reproduce`                   |
| Update one dependency while preferring the other locked versions | `nab lock --upgrade-package urllib3`     |
| Refresh the lock while preferring versions already in it         | `nab lock --lock-policy prefer-existing` |
| Resolve without preferring locked versions                       | `nab lock --lock-policy resolve`         |

Use the same targets, groups and extras that produced the file. Selective upgrades require
`resolution = "highest"`. With a relative upload cutoff such as `P7D`, add `--upgrade` when updating
to admit releases that have since aged past the cutoff.

See [lock policies](../reference/lock-policy.md) for when nab can reuse a file and
[reproducible locks](../reference/reproducibility.md) for what each check verifies.
