<a name="the-resolve-environment"></a>

# Target environment

Nab resolves for the interpreter running the command by default. On a Python 3.14 machine, the
resolve evaluates the markers for that interpreter and platform.

`[tool.nab.environment]` selects a different target. A `python` setting alone changes the Python
version while keeping the host platform. A `platform` setting makes nab model that platform, using
the host's Python version if omitted and CPython if `implementation` is omitted:

```toml
[tool.nab]
build-policy = "never"

[tool.nab.environment]
python = "3.10"             # a version, not a specifier ("3.10" or "3.10.5")
platform = "linux_x86_64"   # a matrix platform id
implementation = "cpython"  # "cpython" (default), "pypy" or "graalpy"
```

- `python` alone keeps the host machine and moves only the interpreter, which is what pip's
  `--python-version` does. `nab lock --python 3.10` does it for one run, as does
  `nab lock --project-environment-python 3.10`.
- `platform` (with or without `implementation`) declares the machine, so the PEP 508 markers are
  synthesized from the platform id. `implementation` needs a `platform`: an interpreter is modelled
  on a declared machine, never on the host's.
- For a declared platform, `build-policy` defaults to `never`. Host metadata builds require an
  `assume-universal-deps` assertion and an explicit build policy. Changing only Python produces a
  warning and keeps the configured build permissions. See [Build policy](build-policy.md).

`platform` accepts a platform ID with default settings, or a table containing the ID and explicit
settings, just like an entry in `[tool.nab.matrix].platforms`.

```toml
[tool.nab]
build-policy = "never"

[tool.nab.environment]
python = "3.13"
platform = { id = "macos_arm64", runs-on-macos = "14.0" }
```

[Platform tags](platform-tags.md) gives their defaults and rules. A bare id sets no system floor and
accepts wheels of any level. Declare `runs-on-macos` to set the oldest supported macOS; wheels
needing a newer one are dropped.

For a specific free-threaded target, run nab on that interpreter or declare
`platform = { id = "linux_x86_64", free-threaded = true }` with Python 3.13 or newer. It accepts
compatible free-threaded and pure Python wheels, excluding standard native and `abi3` wheels.
Enabling the GIL at runtime does not change the build ABI. A Python-only override preserves the host
build where that Python version supports it.

## Marker evaluation and wheel compatibility

PEP 508 markers condition dependencies; PEP 425 tags filter wheels. A version with only incompatible
wheels and no sdist is not a candidate (`pywin32` on Linux). The lockfile records only wheels the
target can install.

Tags filter wheels. A compatible `.tar.gz` sdist can supply a release whose wheels are incompatible
with the target. Enable `allow-zip-sdists` to include legacy `.zip` source archives such as
`pyreadline==2.1`.

The lock records this single target in PEP 751 `environments`; an installer rejects it on other
platforms. See [Lockfiles](lockfile.md). `mode = "universal"` lets nab resolve several targets
together.

## Combining target settings

`[tool.nab.environment]` and `[tool.nab.matrix]` cannot both be set: the matrix already declares one
environment per target. The rule holds however each was declared, in a file or by a flag.

## Replace a marker overlay

Replace `[tool.nab.marker-environment]` with `[tool.nab.environment]`. Use `[environment]` in
`nab.toml`. Set `python` from `python_full_version` or `python_version`, and select the
[platform ID](platform-tags.md) for the previous OS and machine pair. Set `platform-release` and
`platform-version` inside the platform table when a dependency tests those markers.

```toml
[tool.nab.environment]
python = "3.12.4"
platform = { id = "linux_x86_64", platform-release = "6.8.0" }
```

## Python settings

| Setting                                                     | What it controls                                                                                                                          |
| ----------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------- |
| `[tool.nab].requires-python` or `[project].requires-python` | Declares the project's supported range. Nab checks each target and records the range in the lock's top-level `requires-python`.           |
| `[tool.nab.environment].python`                             | Selects one Python version and defaults to the host's. Set it for one run with `--python` or `--project-environment-python`.              |
| `[tool.nab.matrix].python`                                  | Selects a range of minors, paired with the matrix's platforms and implementations. Use `python-patches` to pin a minor to a full version. |

Nab checks `requires-python` at the language minor, as it does for a candidate's `Requires-Python`.
For example, `==3.13` and `>=3.13.2` both admit a 3.13 target, including one pinned to a patch
release. `!=3.13` excludes the entire minor.

A PEP 751 installer checks the full Python version against each selected package's recorded
requirement. If the lock records `>=3.13.2` for a package, installation on 3.13.1 fails even though
the lock covers Python 3.13.

If a declaration excludes the target, the diagnostic names the environment or matrix settings that
select it.

A matrix with one effective target defaults to `specific` and resolves that declared target. A
matrix with multiple targets defaults to `universal`; an explicit `specific` at the same precedence
is an error.

A higher-precedence `--project-mode specific` on the command line outranks the `[tool.nab]` table,
so it selects a single-environment resolve for that run and the declared matrix does not apply. This
is how a universal project takes one single-environment lock without editing its `pyproject.toml`:

```bash
nab lock --project-mode specific --python 3.13
```

## Declaring the environment on the command line

```bash
nab lock --project-environment-python 3.12 \
  --project-environment-platform macos_arm64 runs-on-macos=14.0 \
  --project-environment-implementation cpython \
  --project-build-policy never
```

`--project-environment-platform` accepts one platform id and its tag settings; a second id is an
error. Unspecified axes keep their file values or use the host.
