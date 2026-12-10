# Configuration value readers

Readers accept a setting and a label identifying its source. They validate the setting and return
the value used by the configuration ladder.

| Module         | Reads                                                            |
| -------------- | ---------------------------------------------------------------- |
| `scalars.py`   | Booleans, lists, paths, version bounds, and upload cutoffs       |
| `project.py`   | Dependency groups, conflicts, input declarations, and workspaces |
| `targets.py`   | A single environment, matrix axes, and platform tag settings     |
| `sources.py`   | Indexes, local projects, VCS sources, and archives               |
| `overrides.py` | Artifact and metadata policy for individual packages and indexes |

The CLI option definitions select readers directly. Source precedence and the context used to
interpret paths and durations live in the parent package.
