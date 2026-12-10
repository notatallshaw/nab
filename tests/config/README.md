# Configuration tests

These tests cover configuration files, environment settings, command-line overrides, and the values
commands receive.

| Area                                          | Files                                                                                           |
| --------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| Configuration precedence and discovery        | `test_layers.py`, `test_environment.py`                                                         |
| Configuration fields and overrides            | `test_project_fields.py`, `test_override_fields.py`, `test_table_flags.py`, `test_overrides.py` |
| Command behavior and configuration inspection | `test_inspector.py`, `test_command_settings.py`                                                 |
| Project configuration and resolution inputs   | [`project/`](project/)                                                                          |

`support.py` holds the shared project writers and helpers for applying settings. The environment
census reads the source tree and runs from a checkout.
