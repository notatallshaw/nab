# Project declarations

This package reads the declarations that feed resolution and saved-lock checks.

| Module               | Responsibility                                                                                          |
| -------------------- | ------------------------------------------------------------------------------------------------------- |
| `document.py`        | Read a project document or interpret a script's metadata as a project document.                         |
| `pyproject.py`       | Read project and build requirements, extras, and dependency groups from a parsed table.                 |
| `plan.py`            | Select roots and installation contexts for each conflict fork and carry their effective project inputs. |
| `group_conflicts.py` | Split targets at selection marker boundaries and check the groups' direct version requirements.         |
| `script.py`          | Parse and validate inline script metadata.                                                              |
| `workspace.py`       | Find workspace roots and read member and source declarations.                                           |
| `sources.py`         | Read dependency inputs from local files or hash-verified archives.                                      |
| `dependencies.py`    | Expand selected dependency categories and requirement-file includes.                                    |
| `prepared.py`        | Retain derived declarations for an operation and check whether their source inputs changed.             |

The source reader caches declarations from verified archives for offline use. For local files it
records each requested path, its resolved destination, and its contents. The prepared document
rechecks those inputs before passing the derived declarations to a consumer.

Generic TOML parsing and comparison live in `nab_project.toml_io`. Requirement expansion is shared
with other resolver clients through `nab_provider.requirements.expand`.

Resolution and saved-lock checks use the same plan. A build-requirements plan keeps build settings
and omits the project's runtime selectors. Plans for ordinary dependencies share the prepared
requirements when several forks select the same groups.
