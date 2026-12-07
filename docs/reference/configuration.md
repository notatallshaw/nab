# Configuration

Project settings live in `[tool.nab]` in `pyproject.toml`, or at the top level of a
project-directory `nab.toml`. CLI overrides apply to one run.

## Find the effective value

```bash
nab config list
nab config explain resolution
```

`list` shows the value nab uses for each option and where it came from. Use `explain resolution` to
see which other sources set `resolution` and why nab chose that value. See
[Configuration sources](configuration-sources.md) for file locations, precedence and environment
variables.

## Project settings

Each key links to its defaults and examples. If the key has a dedicated CLI flag, the table lists it
below the key. Every key also accepts a
[`--setting project.KEY=TOML` assignment](configuration-sources.md#cli-overrides). Repeat
`--project-constraint` or `--project-default-group` for multiple entries. For individual matrix and
environment fields, see [target overrides](cli.md#project-overrides).

### Dependencies and versions

| Key                                                                                          | Accepted file values                                     |
| -------------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| [`resolution`](resolution-settings.md#version-preference)<br>`--project-resolution`          | `highest`, `lowest`, `lowest-direct`                     |
| [`constraints`](resolution-settings.md#constraints)<br>`--project-constraint`                | Array of requirements with optional versions and markers |
| [`uploaded-prior-to`](resolution-settings.md#upload-cutoff)<br>`--project-uploaded-prior-to` | Timezone-aware timestamp or `P<n>D`                      |
| [`decision-order`](resolution-settings.md#decision-order)<br>`--project-decision-order`      | `arrival`, `stable`                                      |
| [`default-groups`](selection.md#project-selection-settings)<br>`--project-default-group`     | Array of group names                                     |
| [`base-group`](selection.md#project-selection-settings)<br>`--project-base-group`            | Group name                                               |
| [`build-group`](selection.md#project-selection-settings)<br>`--project-build-group`          | Group name                                               |
| [`conflicts`](../explanation/conflicts.md#declaring-a-conflict)                              | Array of conflict sets                                   |

### Targets and lockfiles

| Key                                                                                       | Accepted file values                                  |
| ----------------------------------------------------------------------------------------- | ----------------------------------------------------- |
| [`mode`](target-matrix.md#choose-a-mode)<br>`--project-mode`                              | `specific`, `universal`                               |
| [`environment`](target-environment.md)                                                    | Table of Python, platform and implementation          |
| [`marker-environment`](target-environment.md)                                             | Marker names mapped to strings (deprecated)           |
| [`matrix`](target-matrix.md)                                                              | Table of target groups and overrides                  |
| [`requires-python`](resolution-settings.md#python-support)<br>`--project-requires-python` | Python version specifier                              |
| [`plans`](lock-plans.md)                                                                  | Plan names mapped to selections and settings          |
| [`input-sources`](lock-plans.md#import-requirements-from-another-project)                 | Source names mapped to directories or pinned archives |
| [`uv-packages`](formats.md#choose-which-local-packages-uv-installs)                       | Package names mapped to booleans                      |
| [`import-uv-packages`](formats.md#import-uvs-package-choices)                             | Boolean                                               |
| [`import-pdm-settings`](formats.md#import-pdm-or-poetry-settings)                         | Boolean                                               |
| [`import-poetry-settings`](formats.md#import-pdm-or-poetry-settings)                      | Boolean                                               |

### Package sources

| Key                                                                 | Accepted file values                    |
| ------------------------------------------------------------------- | --------------------------------------- |
| [`indexes`](indexes.md)                                             | Ordered array of named index tables     |
| [`index`](package-policy.md#index-overrides)                        | Index names mapped to policy overrides  |
| [`local-sources`](dependency-sources.md#local-checkouts-as-sources) | Array of named checkout tables          |
| [`vcs-sources`](dependency-sources.md#pinned-vcs-sources)           | Array of named repository tables        |
| [`vcs`](dependency-sources.md#vcs-policy)                           | VCS policy table                        |
| [`archive-sources`](dependency-sources.md#archive-sources)          | Array of named archive tables           |
| [`workspace`](../how-to/workspaces.md#declaring-a-workspace)        | Table with a list of member directories |

### Artifacts and package overrides

The `--project-dist-policy` flag takes a policy name. Use the file or `--setting` for the table
form.

| Key                                                                                                                                    | Accepted file values                                                                           |
| -------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| [`dist-policy`](distribution-policy.md#installation-artifacts)<br>`--project-dist-policy`                                              | `wheel-only`, `wheel-or-sdist`, `sdist-if-needed`, `sdist-only` or a distribution policy table |
| [`metadata-policy`](distribution-policy.md#dependency-metadata)<br>`--project-metadata-policy`                                         | `match-artifact`, `prefer-wheel`                                                               |
| [`build-policy`](build-policy.md#build-permissions)<br>`--project-build-policy`                                                        | `never`, `build-local`, `build-remote`                                                         |
| [`build-requires-depth`](build-policy.md#build-requirements)<br>`--project-build-requires-depth`                                       | Nonnegative integer                                                                            |
| [`assume-universal-deps`](build-policy.md#assuming-dependencies-are-universal)<br>`--project-assume-universal-deps`                    | Boolean                                                                                        |
| [`assume-consistent-metadata`](distribution-policy.md#assuming-wheel-metadata-is-consistent)<br>`--project-assume-consistent-metadata` | Boolean                                                                                        |
| [`allow-zip-sdists`](distribution-policy.md#supported-source-archives)<br>`--project-allow-zip-sdists`                                 | Boolean                                                                                        |
| [`cache-built-metadata`](package-policy.md#cache-built-metadata)<br>`--project-cache-built-metadata`                                   | Boolean                                                                                        |
| [`packages`](package-policy.md#override-fields)                                                                                        | Package names mapped to overrides                                                              |
| [`package-rules`](package-policy.md#package-selectors)                                                                                 | Array of rules matching packages                                                               |

## User settings

See the [user settings table](configuration-sources.md#environment-variables) for transport, cache,
selection and output options.
