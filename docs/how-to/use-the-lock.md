# Use a lock

Use a Python version and platform covered by the lock. For pip, activate the project's virtual
environment first. See
[Getting started](../tutorial/getting-started.md#install-the-locked-dependencies) for environment
setup.

## Install from `pylock.toml`

pip 26.1 and newer can install the dependencies selected from a PEP 751 lock:

```bash
python -m pip install -r pylock.toml
```

This command selects packages for the current interpreter and platform, including the lock's default
dependency groups.

With pip 26.3 or newer, add an extra listed in the lock by appending its name in brackets. For
example, this installs the `cli` extra along with the default groups.

```bash
python -m pip install -r 'pylock.toml[cli]'
```

Use `--group` to select a named group in place of the lock’s default groups.

```bash
python -m pip install --group pylock.toml:dev
```

Use both options in one command to install the extra, default groups and named group together. These
commands install the project's locked dependencies. See
[Selecting what to lock](../reference/selection.md) before using extras, non-default groups, or
workspace members.

## Install from a native lock

Run the pair of commands for your project from its root. Each sync uses the lock that nab just
wrote.

| Tool   | Write the lock             | Install                 |
| ------ | -------------------------- | ----------------------- |
| uv     | `nab lock --format uv`     | `uv sync --frozen`      |
| Poetry | `nab lock --format poetry` | `poetry sync --no-root` |
| PDM    | `nab lock --format pdm`    | `pdm sync --no-self`    |

The Poetry and PDM commands install dependencies only. Select matching groups or extras when locking
and syncing. For a uv script, run `nab lock --script fetch.py --format uv`, then
`uv run --frozen --script fetch.py`.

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

## Check a committed lock in CI

See [Check or refresh a lock](maintain-a-lock.md) for the CI command and how to update the file.

## Download after a fresh resolve

`nab download pyproject.toml` resolves the project again, then fetches the selected wheels, sdists,
and direct archives. It does not read `pylock.toml`, create `requirements.txt`, or fetch local and
VCS sources.

Use it to collect the files selected across the configured targets. If the files must come from an
existing lock, use one of the workflows above. See the
[lockfile reference](../reference/lockfile.md) for the exact download output.
