# Marker sets

`markersets.py` exposes set operations on parsed packaging markers. `conversions.py` handles
conversion reuse for callers that work with many markers. `marker_syntax.py` reads packaging's
syntax and `python_versions.py` validates the Python values that marker environments supply.

The `_algebra` package groups the internal formula and decision code.

| Module           | Responsibility                                                                 |
| ---------------- | ------------------------------------------------------------------------------ |
| `formula.py`     | Lower marker syntax to formulas, intern atoms, and transform formula trees.    |
| `environment.py` | Prepare, validate, and read environment values for evaluation and restriction. |
| `samples.py`     | Generate representative strings and versions around marker literals.           |
| `rendering.py`   | Render formulas as marker text where the syntax can express them.              |
| `partitions.py`  | Build cells for scalar, membership, and boolean axes using bounded samples.    |
| `operations.py`  | Reuse decisions and partitions and find witnesses over bounded cells.          |
| `rows.py`        | Compare and simplify formulas within pinned environment rows.                  |
| `clauses.py`     | Expand and factor clauses, including membership markers.                       |
| `work.py`        | Account for formula work and manage nested work budgets.                       |

Each cell represents values for which the relevant comparisons have the same answers. Decision and
simplification work is bounded. A decision store shares reusable work for related queries and resets
when the interpreter's integer parsing limit changes.
