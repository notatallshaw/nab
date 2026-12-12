# CLI tests

These tests exercise command selection, failure reporting, locking, and downloads.

| Module                                            | Coverage                                                    |
| ------------------------------------------------- | ----------------------------------------------------------- |
| `test_entrypoint.py`                              | Dispatch, help, exit status, and terminal output            |
| `test_input_validation.py`                        | Project paths and source errors shared by lock and download |
| `test_selection.py`                               | Python targets, project flags, groups, and extras           |
| `test_lock_specific.py`, `test_lock_universal.py` | Locking for one target or a target matrix                   |
| `test_lock_output.py`, `test_lock_reuse.py`       | File output, saved locks, and provenance                    |
| `test_transport.py`, `test_download.py`           | HTTP backend selection, cleanup, and downloads              |

`support.py` contains the project and result builders shared by these tests. `conftest.py` provides
the local HTTP index fixture. Tests with specialized inputs keep their setup beside the case.
