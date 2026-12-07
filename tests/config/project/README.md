# Project configuration tests

These tests read `[tool.nab]` from real project files and check how it becomes a resolution input.

| Area                                                       | Files                                      |
| ---------------------------------------------------------- | ------------------------------------------ |
| Resolution policy, dependency groups, and input projection | `test_policy.py`, `test_conflicts.py`      |
| Single environments and target matrices                    | `test_environment.py`, `test_matrix.py`    |
| Package sources and scoped rules                           | `test_sources.py`, `test_package_rules.py` |
| Workspace discovery and project-level configuration        | `test_workspace.py`                        |

The shared file writers and flag helpers are in [`../support.py`](../support.py).
