# CLI commands

[The CLI dispatcher](../_cli/README.md) imports the selected command after parsing its arguments.
The commands read shared settings in `_run.py` and report output through `output.py`.

| Command       | Work                                                                                               |
| ------------- | -------------------------------------------------------------------------------------------------- |
| `lock.py`     | Select a project or script, prepare lock plans, resolve dependencies, and write or check the lock. |
| `download.py` | Resolve the requested inputs and download the selected files.                                      |
| `config.py`   | Show effective settings and explain which sources supplied them.                                   |
| `cache.py`    | Locate, verify, and clear caches.                                                                  |

`_lock_inputs.py` prepares named plans. `_registry_lock.py` reuses fresh registry results, and
`_legacy_groups.py` checks which dependency groups a native lock can represent.
