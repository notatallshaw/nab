# Resolution targets

| Module           | Responsibility                                                                  |
| ---------------- | ------------------------------------------------------------------------------- |
| `model.py`       | Store the marker environment, wheel tags and identity for one target.           |
| `matrix.py`      | Expand Python, platform and implementation axes into declared targets.          |
| `python.py`      | Normalize Python marker values and apply the provider's Requires-Python policy. |
| `platforms.py`   | Map platform IDs to wheel architectures and marker values.                      |
| `tags.py`        | Describe platforms and rank wheels by tag compatibility.                        |
| `environment.py` | Read the host environment and classify dependencies against prepared markers.   |
| `markers.py`     | Evaluate dependency markers and translate marker-algebra errors.                |
| `boundaries.py`  | Find the Python patch and build boundaries needed to split a target.            |
| `selectors.py`   | Describe a resolved target in generated lockfile markers.                       |

The provider consumes one target at a time. Nab-project coordinates resolution for the expanded
targets and writes the lock. Nab-markersets owns marker parsing and algebra.
