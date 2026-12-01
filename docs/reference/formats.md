# Output formats

What each `nab lock` format writes, where `--output` sends it, and how a universal resolve
represents its targets. See the [CLI](cli.md) for the command and
[Use a lock](../how-to/use-the-lock.md) for installation.

## `--format`

| Value                         | File contents                                                                                            |
| ----------------------------- | -------------------------------------------------------------------------------------------------------- |
| `pylock` (default)            | [PEP 751] lockfile                                                                                       |
| `uv`                          | uv project or script lock                                                                                |
| `pdm`                         | PDM lock                                                                                                 |
| `poetry`                      | Poetry lock                                                                                              |
| `requirements`                | pip requirements sorted by name, with hash lines for index pins and URLs for local, VCS and archive pins |
| `requirements-without-hashes` | The same pins without separate hash lines. Archive URLs retain their digest.                             |

For native locks, select the groups and extras your installer needs. Configure custom indexes in
both nab and Poetry when Poetry must choose between files. Poetry builds archives from their root.
For a package in an archive subdirectory, use PDM or give uv an HTTP or HTTPS archive URL.

<a name="output"></a>

## `--output`

Pass `--output PATH` to choose a destination, or `--output -` for stdout. These are the default
filenames for a project and a script named `app.py`. Script outputs are written beside the script.

| Format                                  | Project            | Script                    |
| --------------------------------------- | ------------------ | ------------------------- |
| `pylock`                                | `pylock.toml`      | `pylock.app.toml`         |
| `pdm`                                   | `pdm.lock`         | `app.py.pdm.lock`         |
| `poetry`                                | `poetry.lock`      | `app.py.poetry.lock`      |
| `uv`                                    | `uv.lock`          | `app.py.lock`             |
| Either requirements format (one target) | `requirements.txt` | `app.py.requirements.txt` |

A build lock or [named plan](lock-plans.md) has its own default filename. For example:

| Format                     | `--build-requirements`   | `--plan ci`           |
| -------------------------- | ------------------------ | --------------------- |
| `pylock`                   | `pylock.build.toml`      | `pylock.ci.toml`      |
| `pdm`                      | `build.pdm.lock`         | `ci.pdm.lock`         |
| `poetry`                   | `build.poetry.lock`      | `ci.poetry.lock`      |
| `uv`                       | `build.uv.lock`          | `ci.uv.lock`          |
| Either requirements format | `build-requirements.txt` | `ci.requirements.txt` |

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

When a dependency marker splits a Python minor at a patch version, its slices can share a file if
the rendered requirements are identical, including any hashes. Other path collisions fail. The error
lists template variables that distinguish the targets. If no variable distinguishes them, use pylock
output.

## Choose which local packages uv installs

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

Nab reads `[tool.uv].package` from the root project and the local projects it already knows about
from its workspace and local-source settings. It uses the usual source defaults where no choice is
declared.

Choose the import or the manual `uv-packages` table. An enabled import and a manual table cannot be
used together.

## Check and update a native lock

For uv, Poetry and PDM output, nab warns when requirements in the tool's legacy `dev-dependencies`
declaration are missing from the corresponding `[dependency-groups]` group. Move them to that group
as PEP 508 requirements and select it when locking.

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
