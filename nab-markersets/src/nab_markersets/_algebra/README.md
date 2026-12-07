# Marker algebra

`MarkerSet` uses this package to compare the environments that PEP 508 markers describe.

| Modules                        | Responsibility                                                                                            |
| ------------------------------ | --------------------------------------------------------------------------------------------------------- |
| `formula.py`, `environment.py` | Represent comparisons and combine them into formulas. Read environment values for evaluation.             |
| `samples.py`, `partitions.py`  | Choose representative values where the referenced comparisons have the same results throughout each cell. |
| `operations.py`, `rows.py`     | Decide formulas over those cells. Compare and simplify markers when some environment values are fixed.    |
| `clauses.py`, `rendering.py`   | Factor membership tests and turn supported formulas back into marker text.                                |
| `work.py`                      | Bound formula work across operations that share a budget.                                                 |

A comparison can stop if its work budget runs out. Callers handle that through
`IntractableMarkerSet`.
