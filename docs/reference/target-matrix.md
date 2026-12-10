# Target matrix

Resolve CPython 3.10 through 3.15 on Linux and macOS into one lock:

```toml
[tool.nab.matrix]
python = ">=3.10,<3.16"
platforms = ["linux_x86_64", "macos_arm64"]
```

Nab expands the range over the Python minors it supports as targets. Each selected minor is paired
with each platform. CPython is the default implementation. Targets must satisfy the project's
`requires-python`. The multi-target lockfile format is experimental. For commands and output
formats, see [Lock for multiple environments](../how-to/lock-multiple-environments.md).

<a name="matrix-include"></a>

## Add target groups with `include`

Prefer `include` for additional combinations, such as PyPy 3.11 on Windows:

```toml
[tool.nab.matrix]
python = ">=3.10,<3.16"
platforms = ["linux_x86_64", "macos_arm64"]

# Add a group outside the base Python/platform combinations.
[[tool.nab.matrix.include]]
python = "==3.11"
platforms = ["windows_amd64"]
implementations = ["pypy"]
```

Each entry inherits omitted settings and replaces supplied values in full. Entries expand
independently; they do not modify the base or one another. Exact duplicate targets merge, while
different platform settings remain distinct.

<a name="matrix-free-threaded"></a>

## Select Python builds

Use `free-threaded` to select both CPython builds for 3.14 and 3.15.

```toml
[tool.nab.matrix]
python = ">=3.14,<3.16"
platforms = ["linux_x86_64", "windows_amd64"]
free-threaded = [false, true]
```

Use `false` for non-free-threaded only, or `true` for free-threaded only. Scalars are shorthand for
one-element lists. Every selected combination must be supported: free-threaded targets require
CPython 3.13 or newer. Empty or repeated selections are errors.

When the builds need different Python ranges, use `include`:

```toml
[tool.nab.matrix]
python = ">=3.10,<3.16"
platforms = ["linux_x86_64", "macos_arm64", "windows_amd64"]

# Add free-threaded builds only for 3.15.
[[tool.nab.matrix.include]]
python = "==3.15"
free-threaded = true
```

`free-threaded` selects the compiled ABI, regardless of runtime GIL settings, and replaces any
platform-level flag. Both builds must share package selections and pins: PEP 508 has no threading
marker. Nab rejects incompatible selections; installers choose the compatible wheel. The former
`python-builds` list is replaced by this boolean axis.

## Specialize selected implementations with `overrides`

Use an override when the specialization should follow CLI implementation selection:

```toml
[tool.nab.matrix]
python = ">=3.10,<3.16"
platforms = ["linux_x86_64", "macos_arm64"]
implementations = ["cpython", "pypy"]

# Apply only while PyPy is selected.
[tool.nab.matrix.overrides.implementations.pypy]
python = "==3.11"
platforms = ["linux_x86_64"]
```

```bash
# Resolve CPython on both platforms; leave the PyPy override inactive.
nab lock --project-matrix-implementations cpython

# Resolve only PyPy 3.11 on Linux.
nab lock --project-matrix-implementations pypy
```

An override can replace `python`, `platforms` or `free-threaded`; it does not enable an
implementation. Inactive overrides are still validated. An explicit PyPy `include`, by contrast,
remains active when the CLI narrows the base implementations to CPython.

For an include entry, apply settings in this order:

```text
shared defaults
      |
      v
implementation override (if selected)
      |
      v
explicit include values (highest priority)
```

Declare overrides and includes in `pyproject.toml` or the project-directory `nab.toml`.

## Order targets and pin patch releases

Nab resolves newer Python minors first by default. For example, this matrix resolves 3.13, 3.12, and
then 3.11 as exactly 3.11.4:

```toml
[tool.nab.matrix]
python = ">=3.11,<3.14"
platforms = ["linux_x86_64"]
python-patches = { "3.11" = "3.11.4" }
```

A target pinned to Python 3.11.4 on Linux x86-64 has the label `py311-patch3.11.4-linux_x86_64`.

Successful pins become preferences for later targets. Resolving newer Python versions first lets
those versions select newer releases before older targets narrow the choice. Set
`python-order = "asc"` to resolve older minors first. Order and patch pins apply to all entries.
Within a minor, base targets precede includes in declaration order. Groups retain platform and
implementation order; overrides retain shared platform-ID order before adding new IDs. Without a
patch pin, Nab can [split a minor at dependency-marker boundaries](../explanation/universal.md).

## Set shared defaults for one run

```bash
nab lock \
  --project-matrix-python '>=3.11,<3.14' \
  --project-matrix-platforms windows_amd64 linux_x86_64 libc=musl runs-on-libc=1.2 \
  --project-matrix-python-patches 3.11=3.11.4
```

Each flag replaces one shared key. Overrides and explicit include values retain precedence. Without
a file matrix, the Python and platform flags are required. Select builds with boolean tokens:

```bash
# Both ABI values.
nab lock --project-matrix-free-threaded false true

# One ABI value.
nab lock --project-matrix-free-threaded true
nab lock --project-matrix-free-threaded false
```

Omitting the flag keeps the configured selection.

## Choose a mode

```bash
# Resolve the host environment instead of a file's matrix.
nab lock --project-mode specific
```

With no explicit mode, one distinct matrix target selects `specific`; multiple targets select
`universal`. `mode = "universal"` also permits a singleton. `mode = "specific"` rejects multiple
targets at the same precedence; a higher-precedence CLI flag suppresses the file matrix.

## Settings

| Key               | Accepted values and defaults                                                                       |
| ----------------- | -------------------------------------------------------------------------------------------------- |
| `python`          | Required PEP 440 range over known Python minors.                                                   |
| `platforms`       | Required list of platform IDs or [compatibility tables](platform-tags.md).                         |
| `implementations` | A list containing `"cpython"`, `"pypy"`, or both. Defaults to `["cpython"]`.                       |
| `free-threaded`   | `false`, `true`, or a list containing either or both. Inherits the platform settings when omitted. |
| `include`         | List of additional target groups. Defaults to an empty list.                                       |
| `overrides`       | Optional [settings for one implementation](#specialize-selected-implementations-with-overrides).   |
| `python-order`    | `"desc"` (default) resolves newer minors first. `"asc"` resolves older minors first.               |
| `python-patches`  | Optional map from a minor to one full Python version.                                              |

Ranges select language minors: use `==3.11`, not `==3.11.4`. Put patch pins in `python-patches`.
Full Python versions accept up to three release components and prerelease, development and local
suffixes; nonzero epochs and post releases are rejected. Empty effective ranges, unknown platforms
or implementations, and unsupported interpreter/ABI combinations are errors.
