# Named dependency locks

A plan names a selection of dependencies, settings and an output file.

## Create named locks

To give CI its own lock, add a plan to `pyproject.toml`. This example includes the project's runtime
dependencies and its existing `test` group.

```toml
[tool.nab.plans.ci]
groups = ["test"]
```

```bash
nab lock --plan ci
python -m pip install -r pylock.ci.toml
```

Add another plan for a different selection. For example, lock the build requirements on their own:

```toml
[tool.nab.plans.build]
build-requirements = true
```

Run `nab lock --all-plans` to write both files. In CI, run `nab lock --all-plans --locked` to check
them.

## Choose requirements and settings

Declare plans in `[tool.nab.plans.NAME]` in `pyproject.toml`, or `[plans.NAME]` in `nab.toml`.
Inspect them with `nab config get plans`.

| Key                  | Value                                   | Effect                                                                                              |
| -------------------- | --------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `dependencies`       | Boolean                                 | Include runtime dependencies. Defaults to true unless `build-requirements` is true.                 |
| `build-requirements` | Boolean                                 | Include static `[build-system].requires`. Defaults to false.                                        |
| `groups`             | Array of names                          | Select local dependency groups.                                                                     |
| `extras`             | Array of names                          | Select project extras.                                                                              |
| `inputs`             | Table keyed by source name              | [Import requirements](#import-requirements-from-another-project) from other projects.               |
| `settings`           | Table of resolution settings            | Override inherited settings for this plan. Explicit CLI settings take precedence.                   |
| `format`             | An [output format](formats.md#--format) | Override the workflow's file setting. `--format` and `NAB_FORMAT` take precedence.                  |
| `output`             | File path                               | Override the [default filename](formats.md#--output). Relative paths start beside the project file. |

Each plan selects its own groups, extras and build inputs. To change a named lock's selection, edit
the plan. Project default groups apply to ordinary locks.

To sync a named selection with uv, PDM or Poetry, set the plan's `output` to the installer's project
filename. See [Install from a native lock](../how-to/use-the-lock.md#install-from-a-native-lock).

Plans with the same selections and settings can write different formats from one resolve. Each
output keeps its own refresh command and saved-lock checks. Different saved version preferences or
upload cutoffs can require separate resolves. Plans that resolve separately still share index
listings and package metadata when the index routes and build settings allow it. This sharing lasts
for one invocation and also works with `--no-cache`.

Use `nab lock --all-plans` to refresh every declared plan and `nab lock --all-plans --locked` to
check the files. A batch checks the option names and values in every plan’s `settings` table,
verifies that its input sources are declared and checks for duplicate output paths before writing
the first lock. Both the individual and batch commands support `--upgrade` and `--reproduce`. To
select a default plan in user configuration, set `plan = "ci"` or `NAB_PLAN=ci`. `--all-plans`
overrides that default. On the command line, choose either `--all-plans` or a single plan.

## Import requirements from another project

Give each source directory or hash-pinned archive a name. Each plan chooses the declarations to read
from it. This example adds another project's test group alongside local tools:

```toml
[tool.nab.input-sources.shared]
path = "../shared-tools"

[tool.nab.plans.checks]
groups = ["tools"]
inputs.shared = { groups = ["test"] }
```

A different plan can select other groups from `shared`. For an archive, use `url` and `sha256` in
place of `path`. Local paths start beside the project file. Each input accepts `groups`, `extras`,
`dependencies`, `build-requirements` and `requirements-files`. To select several projects from a
single source tree, use its `projects` array.

The source contributes requirements. Install its distribution separately if the session runs its
code. A saved-lock check rereads local declarations. For remote declarations it needs the verified
files from the cache or access to the pinned archive. See
[dependency inputs](../how-to/dependency-inputs.md) for the supported formats.
