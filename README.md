# nab

Nab resolves dependencies for the Python versions and platforms you declare. It writes one PEP 751
`pylock.toml` that an installer such as pip can use in any of those environments. Nab is
experimental.

[Documentation](https://nab.readthedocs.io/en/stable/) ·
[What nab locks](https://nab.readthedocs.io/en/stable/explanation/locking.html) ·
[First universal lock](https://nab.readthedocs.io/en/stable/tutorial/getting-started.html)

## Install

```bash
pipx install nab
nab --version
```

Or install with uv:

```bash
uv tool install nab
```

Nab runs on CPython 3.10 and newer. See
[installation options](https://nab.readthedocs.io/en/stable/how-to/install.html).

## Example project

Save this as `pyproject.toml` in a new directory:

```toml
[project]
name = "example"
version = "0.1.0"
requires-python = ">=3.12,<3.16"
dependencies = ["requests>=2,<3"]

[tool.nab.matrix]
python = ">=3.12,<3.16"
platforms = ["linux_x86_64", "macos_arm64"]
```

Generate the lock with your installed command or run it once with `uvx nab lock pyproject.toml`:

```bash
nab lock pyproject.toml
```

Install from it in a covered virtual environment with pip 26.1 or newer:

```bash
python -m pip install -r pylock.toml
```

## Locking defaults

- Each target uses its own preferred wheel metadata and checks dependency `Requires-Python` bounds.
  See [what nab locks](https://nab.readthedocs.io/en/stable/explanation/locking.html).
- Remote metadata builds require permission. Universal locks disable all metadata builds by default.
  Your installer may still build a locked source distribution. See
  [build policy](https://nab.readthedocs.io/en/stable/reference/build-policy.html).
- Yanked files require an active exact pin. See
  [yanking](https://nab.readthedocs.io/en/stable/reference/yanking.html).

## Project guides

- [Choose dependencies, extras and groups](https://nab.readthedocs.io/en/stable/how-to/choose-dependencies.html).
- [Use a workspace, package index or direct source](https://nab.readthedocs.io/en/stable/how-to/index.html#use-other-package-sources).
- [Choose a lock format](https://nab.readthedocs.io/en/stable/reference/formats.html) for pip, uv,
  Poetry or PDM.

## Policy overrides

Nab uses dependency requirements to select which releases a policy overrides.

### Allow a reviewed update during a cooldown

Keep a seven-day cooldown, with an exception for reviewed files of `certifi` 2026.10.19:

```toml
[tool.nab]
uploaded-prior-to = "P7D"

[tool.nab.packages."certifi==2026.10.19"]
uploaded-prior-to = "2026-10-20T02:24:17Z"
```

The fixed cutoff excludes later uploads of the same version. Other versions keep the global
cooldown.

### Use an index without upload times

Disable the cutoff only for an internal index that does not publish upload times:

```toml
[tool.nab]
uploaded-prior-to = "P7D"

[[tool.nab.indexes]]
name = "pypi"
url = "https://pypi.org/simple/"

[[tool.nab.indexes]]
name = "internal"
url = "https://packages.example.com/simple/"

[tool.nab.index.internal]
uploaded-prior-to = false
```

See
[package and index policies](https://nab.readthedocs.io/en/stable/reference/package-policy.html).

## Universal lock benchmark

Cold and warm cache timings compare nab with uv, Poetry and PDM. See the
[benchmark settings](benchmarks/project/README.md#published-universal-lock-comparison) and
[lock reuse policy](https://nab.readthedocs.io/en/stable/reference/lock-policy.html).

Creating a fresh lock for NumPy, pandas, SciPy, Matplotlib and scikit-learn:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/_static/universal-lock-scientific9-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="docs/_static/universal-lock-scientific9-dark.svg">
    <img src="https://raw.githubusercontent.com/notatallshaw/nab/main/docs/_static/universal-lock-scientific9-light.svg" alt="Fresh scientific lock, cold and warm caches: Nab default, Nab performance, uv, Poetry and PDM. Shorter is faster." width="1080">
  </picture>
</p>

Relocking NumPy, pandas, SciPy, Matplotlib and scikit-learn with unchanged inputs. Saved-lock reuse
can be a no-op:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: light)" srcset="docs/_static/universal-lock-relock-scientific9-light.svg">
    <source media="(prefers-color-scheme: dark)" srcset="docs/_static/universal-lock-relock-scientific9-dark.svg">
    <img src="https://raw.githubusercontent.com/notatallshaw/nab/main/docs/_static/universal-lock-relock-scientific9-light.svg" alt="Unchanged scientific project with an existing lock, cold and warm caches: Nab default, Nab performance, uv, Poetry and PDM. Shorter is faster." width="1080">
  </picture>
</p>

## Libraries

Use the generic PubGrub resolver, PEP 508 marker algebra or Python package file selection in your
own tool. See [the package map](https://nab.readthedocs.io/en/stable/explanation/packages.html) for
library entry points and the [CLI walkthrough](src/nab/_cli/README.md) for the command layout.
