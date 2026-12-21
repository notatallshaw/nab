# Output formats

What each `nab lock` format writes, where `--output` sends it, and how a universal resolve
represents its targets. See the [CLI](cli.md) for the command and
[Use a lock](../how-to/use-the-lock.md) for installation.

## `--format`

| Value                         | Default project output                                                                              |
| ----------------------------- | --------------------------------------------------------------------------------------------------- |
| `pylock` (default)            | `pylock.toml`, a [PEP 751] lockfile                                                                 |
| `pdm`                         | `pdm.lock` for PDM                                                                                  |
| `poetry`                      | `poetry.lock` for Poetry                                                                            |
| `uv`                          | `uv.lock` for uv                                                                                    |
| `requirements`                | `requirements.txt` for one target. Index pins include hashes. Local, VCS and archive pins use URLs. |
| `requirements-without-hashes` | The same pins, sorted by name, without separate hash lines. Archive URLs keep their digest.         |

For native locks, select the groups and extras your installer needs. Poetry builds archives from
their root. For a package in an archive subdirectory, use PDM or give uv an HTTP or HTTPS archive
URL.

Nab uses its own settings by default. Import another tool's configuration by enabling
[`import-uv-packages`](#import-uvs-package-choices),
[`import-pdm-settings` or `import-poetry-settings`](#import-pdm-or-poetry-settings).

<a name="output"></a>

## `--output`

Pass `--output PATH` to choose a destination, or `--output -` for stdout. Scripts, build
requirements and [named plans](lock-plans.md) have their own defaults.

### Scripts

For a script named `app.py`, nab writes these files beside the script. For either requirements
format, a single target produces `app.py.requirements.txt`.

| Format   | Script filename      |
| -------- | -------------------- |
| `pylock` | `pylock.app.toml`    |
| `pdm`    | `app.py.pdm.lock`    |
| `poetry` | `app.py.poetry.lock` |
| `uv`     | `app.py.lock`        |

### Build requirements and named plans

A build lock uses `build` in its filename. A named plan uses the plan name. The examples below show
the defaults for `--build-requirements` and `--plan ci`, respectively.

| Format   | Build lock and named lock                |
| -------- | ---------------------------------------- |
| `pylock` | `pylock.build.toml` and `pylock.ci.toml` |
| `pdm`    | `build.pdm.lock` and `ci.pdm.lock`       |
| `poetry` | `build.poetry.lock` and `ci.poetry.lock` |
| `uv`     | `build.uv.lock` and `ci.uv.lock`         |

Both requirements formats use `build-requirements.txt` for a build lock and `ci.requirements.txt`
for the named plan.

### Requirements for several targets

When a project or script resolves for multiple targets, both requirements formats print one block
per target to stdout by default. Use an output template to get a separate file for each target.

A requirements `--output` template writes one file per target. The variables are `{python_version}`,
`{platform_id}`, and `{selection}`, which names the conflict fork a target belongs to (`extra-cpu`,
`group-black22.group-isort5`, empty when the resolve did not fork). The status line labels each
target as a `tuple`:

```console
$ nab lock --format requirements-without-hashes --extras cpu gpu \
    --output 'req-{python_version}-{selection}.txt'
Wrote req-3.12-extra-cpu.txt (12 packages, tuple py312-linux_x86_64-extra-cpu)
Wrote req-3.12-extra-gpu.txt (14 packages, tuple py312-linux_x86_64-extra-gpu)
```

Nab renders every target before writing the files. A missing required hash stops the command before
it replaces any destination.

When a dependency marker splits a Python minor at a patch version, its slices can share a file if
the rendered requirements are identical, including any hashes. Other path collisions fail. The error
lists template variables that distinguish the targets. If no variable distinguishes them, use pylock
output.

## Choose which local packages uv installs

When `[project].version` is present, use a quoted PEP 440 version such as `version = "1.2"`.

Set package names in `[tool.nab.uv-packages]` in `pyproject.toml` or `[uv-packages]` in `nab.toml`.
Nab writes an editable source for `true` and a virtual source for `false`. When uv reads the lock, a
virtual source contributes its dependencies without installing the local package itself.

```toml
[tool.nab.uv-packages]
example-app = true
example-docs = false
```

Without an explicit override, Nab uses the presence of `[build-system]` to classify the root project
and members of a
[workspace without a root project](../how-to/workspaces.md#lock-a-uv-workspace-without-a-root-project).
Other resolved local sources retain their editable or directory type.

## Import uv's package choices

To reuse uv's package choices in a Nab-generated uv lock, set `import-uv-packages = true` in
`[tool.nab]` or at the top level of `nab.toml`. For a single run, pass
`--setting project.import-uv-packages=true`.

This imports `[tool.uv].package` from the root `pyproject.toml` and the `pyproject.toml` files for
local sources and workspace members. Nab uses its source defaults where a project leaves that field
unset.

Choose the import or the manual `uv-packages` table. An enabled import and a manual table cannot be
used together.

## Import PDM or Poetry settings

Enable `import-pdm-settings` or `import-poetry-settings` in `[tool.nab]` or at the top level of
`nab.toml`. For one run, pass `--setting project.import-pdm-settings=true` or
`--setting project.import-poetry-settings=true`. Each setting applies to its own lock format.

An enabled import adds that tool's settings to the lock's freshness hash. Poetry output also uses
the repository names from `[[tool.poetry.source]]` for custom indexes. Configure the indexes used
for resolution in nab. Entries with an explicit Poetry repository URL need a string `name` and
`url`.

When an import is enabled, nab warns about legacy `dev-dependencies` without matching entries in
`[dependency-groups]`. Declare them there as PEP 508 requirements and select the group when locking.

## Check and update a native lock

Locks written by nab retain the target and input information needed by `--locked`, `--reproduce`,
`--lock-policy` and `--upgrade-package`. For example:

```console
nab lock --format poetry --locked
nab lock --format poetry --upgrade-package urllib3
```

`--locked` checks local artifact hashes and the project metadata used by the native consumer. Use
`--reproduce` to compare a fresh resolve with the saved installer fields.

## Universal output

Universal mode (`[tool.nab].mode = "universal"`) is supported for each format:

- `pylock` produces one PEP 751 file. Pins shared by every target appear once; divergent pins use
  environment markers.

  A minor split at a micro boundary contributes one entry per slice. See [Lockfiles](lockfile.md)
  and [Universal resolution](../explanation/universal.md).

- `pdm` records the supported targets and attaches environment markers to packages that differ
  across them.
  [PDM’s target parser](https://github.com/pdm-project/dep-logic/blob/0.8.1/src/dep_logic/tags/tags.py#L87-L97)
  does not support GraalPy or Android API levels. Use `pylock` for those targets.
  On LoongArch, PDM also skips manylinux wheels. Use `pylock` if a package has no compatible
  pure Python wheel, `linux_loongarch64` wheel or source distribution in the lock.

- When either requirements format prints multiple targets together, each target's pins follow a
  `# label` header. Use an output template to create separate requirements files for pip.

- `uv` records supported environments and selects dependency edges by target.

- `poetry` records the supported environments on the package markers for each group.

Install within the targets you resolved. If two targets admit different files for the same version
from one index, use a separate native lock plan for each. PDM also needs a separate plan when a
package has different environment markers for different groups.

If any target fails, nab writes no lock or requirements output. The report goes to stderr and the
command exits `1`; see [Resolution failures](diagnostics.md).

Set `format` in `nab.toml` or `NAB_FORMAT` to choose a workflow default. `--format` overrides it.

[pep 751]: https://packaging.python.org/en/latest/specifications/pylock-toml/
