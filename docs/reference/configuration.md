# Configuration

Project settings live in `[tool.nab]` in `pyproject.toml`, or at the top level of a
project-directory `nab.toml`. CLI overrides apply to one run.

## Find the effective value

```bash
nab config list
nab config explain resolution
```

`list` shows each option's value and winning source. `explain` also shows sources that lost. See
[Configuration sources](configuration-sources.md) for file locations, precedence and environment
variables.

## Project settings

Select a key for defaults, table fields and examples. Every key accepts
[`--setting project.KEY=TOML`](configuration-sources.md#cli-overrides). Some also have a dedicated
flag. Repeat `--project-constraint` or `--project-default-group` for multiple entries. The
`--project-dist-policy` flag takes a policy name.

| Key                                                                       | File value                                                                                     | CLI flag                               |
| ------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- | -------------------------------------- |
| [`allow-zip-sdists`](distribution-policy.md)                              | Boolean                                                                                        | `--project-allow-zip-sdists`           |
| [`archive-sources`](dependency-sources.md#archive-sources)                | Array of named archive tables                                                                  | `--setting`                            |
| [`assume-consistent-metadata`](distribution-policy.md)                    | Boolean                                                                                        | `--project-assume-consistent-metadata` |
| [`assume-universal-deps`](build-policy.md)                                | Boolean                                                                                        | `--project-assume-universal-deps`      |
| [`base-group`](selection.md)                                              | Group name                                                                                     | `--project-base-group`                 |
| [`build-group`](selection.md)                                             | Group name                                                                                     | `--project-build-group`                |
| [`build-policy`](build-policy.md)                                         | `never`, `build-local`, `build-remote`                                                         | `--project-build-policy`               |
| [`build-requires-depth`](build-policy.md)                                 | Nonnegative integer                                                                            | `--project-build-requires-depth`       |
| [`cache-built-metadata`](package-policy.md)                               | Boolean                                                                                        | `--project-cache-built-metadata`       |
| [`conflicts`](../explanation/conflicts.md)                                | Array of conflict sets                                                                         | `--setting`                            |
| [`constraints`](resolution-settings.md)                                   | Array of requirements with optional versions and markers                                       | `--project-constraint`                 |
| [`decision-order`](resolution-settings.md#decision-order)                 | `arrival`, `stable`                                                                            | `--project-decision-order`             |
| [`default-groups`](selection.md)                                          | Array of group names                                                                           | `--project-default-group`              |
| [`dist-policy`](distribution-policy.md)                                   | `wheel-only`, `wheel-or-sdist`, `sdist-if-needed`, `sdist-only` or a distribution policy table | `--project-dist-policy`                |
| [`environment`](target-environment.md)                                    | Table of Python, platform and implementation                                                   | `--setting`                            |
| [`import-uv-packages`](formats.md#import-uvs-package-choices)             | Boolean                                                                                        | `--setting`                            |
| [`index`](package-policy.md#index-overrides)                              | Index names mapped to policy overrides                                                         | `--setting`                            |
| [`indexes`](indexes.md)                                                   | Ordered array of named index tables                                                            | `--setting`                            |
| [`input-sources`](lock-plans.md#import-requirements-from-another-project) | Source names mapped to directories or pinned archives                                          | `--setting`                            |
| [`local-sources`](dependency-sources.md#local-checkouts-as-sources)       | Array of named checkout tables                                                                 | `--setting`                            |
| [`marker-environment`](target-environment.md)                             | Marker names mapped to strings (deprecated)                                                    | `--setting`                            |
| [`matrix`](target-matrix.md)                                              | Table of target groups and overrides                                                           | `--setting`                            |
| [`metadata-policy`](distribution-policy.md)                               | `match-artifact`, `prefer-wheel`                                                               | `--project-metadata-policy`            |
| [`mode`](target-matrix.md)                                                | `specific`, `universal`                                                                        | `--project-mode`                       |
| [`package-rules`](package-policy.md)                                      | Array of rules matching packages                                                               | `--setting`                            |
| [`packages`](package-policy.md)                                           | Package names mapped to overrides                                                              | `--setting`                            |
| [`plans`](lock-plans.md)                                                  | Plan names mapped to selections and settings                                                   | `--setting`                            |
| [`requires-python`](resolution-settings.md)                               | Python version specifier                                                                       | `--project-requires-python`            |
| [`resolution`](resolution-settings.md#version-preference)                 | `highest`, `lowest`, `lowest-direct`                                                           | `--project-resolution`                 |
| [`uploaded-prior-to`](resolution-settings.md)                             | Timezone-aware timestamp or `P<n>D`                                                            | `--project-uploaded-prior-to`          |
| [`uv-packages`](formats.md#choose-which-local-packages-uv-installs)       | Package names mapped to booleans                                                               | `--setting`                            |
| [`vcs`](dependency-sources.md#vcs-policy)                                 | VCS policy table                                                                               | `--setting`                            |
| [`vcs-sources`](dependency-sources.md#pinned-vcs-sources)                 | Array of named repository tables                                                               | `--setting`                            |
| [`workspace`](../how-to/workspaces.md)                                    | Table with a list of member directories                                                        | `--setting`                            |

## User settings

See the [user settings table](configuration-sources.md#environment-variables) for transport, cache,
selection and output options.

```{toctree}
---
hidden:
---
resolution-settings
lock-policy
target-environment
target-matrix
platform-tags
indexes
package-policy
metadata-overrides
distribution-policy
dependency-sources
configuration-sources
```
