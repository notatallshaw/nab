# Use a lock

Use a Python version and platform covered by the lock. For pip, activate the project's virtual
environment first. See
[Getting started](../tutorial/getting-started.md#install-the-locked-dependencies) for environment
setup.

## Install from `pylock.toml`

With pip 26.1 or newer, run `python -m pip install -r pylock.toml` to install for the current
interpreter and platform. Pip includes the lock's default groups.

Use pip 26.3 or newer to select extras and named groups. Add the following arguments to
`python -m pip install`.

| Include these selections                  | Arguments                                       |
| ----------------------------------------- | ----------------------------------------------- |
| Default groups and the `cli` extra        | `-r 'pylock.toml[cli]'`                         |
| The `dev` group                           | `--group pylock.toml:dev`                       |
| The `dev` group and the `cli` extra       | `--group 'pylock.toml[cli]:dev'`                |
| Default groups, `dev` and the `cli` extra | `-r 'pylock.toml[cli]' --group pylock.toml:dev` |

Pip includes eligible packages without extra or group conditions in every case. See
[pip's group selection guide](https://pip.pypa.io/en/stable/user_guide/#non-default-groups-in-lock-files).

See [Selecting what to lock](../reference/selection.md) before using extras, non-default groups, or
workspace members.

## Install from a native lock

From the project directory, write the lock for your installer, then sync from it.

| Tool   | Write the lock             | Install                 |
| ------ | -------------------------- | ----------------------- |
| uv     | `nab lock --format uv`     | `uv sync --frozen`      |
| Poetry | `nab lock --format poetry` | `poetry sync --no-root` |
| PDM    | `nab lock --format pdm`    | `pdm sync --no-self`    |

The Poetry and PDM commands install dependencies only. Select matching groups or extras when locking
and syncing. To carry settings into the generated lock, opt in to importing
[uv package choices](../reference/formats.md#import-uvs-package-choices) or
[PDM or Poetry settings](../reference/formats.md#import-pdm-or-poetry-settings). For a standalone
script, follow the [script guide](scripts.md).

## Install from hashed requirements

If you want requirements output, resolve directly to that format and require every selected file to
match its recorded hashes:

```bash
nab lock --format requirements pyproject.toml
python -m pip install --require-hashes -r requirements.txt
```

The first command performs a fresh resolve; it does not convert `pylock.toml`. Keep the generated
`requirements.txt` if you want to reuse those exact pins.

The file records hashes, not the index that supplied each package. Configure pip to select each
package from the same index nab used.

### Hash-checking limits

Use this path only when every requirement is hash-checkable. Nab refuses the format if a recorded
index file lacks an accepted hash; archive pins carry their digest in the URL. Local and VCS pins
are not hashable.

For local or VCS dependencies, omit hash checking:

```bash
nab lock --format requirements-without-hashes
python -m pip install -r requirements.txt
```

For several targets, use an [output template](../reference/formats.md#--output) and install the file
for your environment.

## Build an offline wheelhouse

For one environment, start with hashed requirements containing only index pins. Download one
compatible wheel for every pin:

```bash
python -m pip download --only-binary=:all: --require-hashes \
    --dest wheelhouse -r requirements.txt
```

Run that command with the index configuration that selects the files nab hashed, and with the Python
and platform you will install on.

It fails if any pin has no compatible wheel, instead of leaving an sdist whose build dependencies
may be missing offline.

Install from the directory without consulting an index:

```bash
python -m pip install --no-index --find-links wheelhouse \
    --require-hashes -r requirements.txt
```

This workflow does not cover local, VCS, or direct archive lines. Those lines name their source
directly rather than selecting a wheel from `wheelhouse`.

## Check or refresh a lock

Run these commands from the project directory. They use `pylock.toml` by default. For a uv, Poetry
or PDM lock written by nab, pass its [format](../reference/formats.md#--format) each time.

| Task                                                             | Command                                   |
| ---------------------------------------------------------------- | ----------------------------------------- |
| Check the committed solution in CI without changing it           | `nab lock --locked --lock-policy resolve` |
| Resolve again and check that the result matches                  | `nab lock --reproduce`                    |
| Update one dependency while preferring the other locked versions | `nab lock --upgrade-package urllib3`      |
| Refresh the lock while preferring versions already in it         | `nab lock --lock-policy prefer-existing`  |
| Resolve without preferring locked versions                       | `nab lock --lock-policy resolve`          |

Use the same targets, groups and extras that produced the file. Selective upgrades require
`resolution = "highest"`. With a relative upload cutoff such as `P7D`, add `--upgrade` when updating
to admit releases that have since aged past the cutoff.

See [lock policies](../reference/lock-policy.md) for when nab can reuse a file and
[reproducible locks](../reference/reproducibility.md) for what each check verifies.

## Download after a fresh resolve

`nab download pyproject.toml` resolves the project again, then fetches the selected wheels, sdists,
and direct archives. It does not read `pylock.toml`, create `requirements.txt`, or fetch local and
VCS sources.

Use it to collect the files selected across the configured targets. If the files must come from an
existing lock, use one of the workflows above. See the
[lockfile reference](../reference/lockfile.md) for the exact download output.
