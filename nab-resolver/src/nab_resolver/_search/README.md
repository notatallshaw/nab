# Resolver search

`decide.py` picks a package and version. `propagate.py` narrows the remaining choices, and
`conflict.py` learns a clause and backtracks when a choice cannot work.

`partial_solution.py` keeps the assignment trail. `decision_queue.py` orders fresh choices,
`deferred.py` tracks choices blocked on more candidates, and `incompat_index.py` indexes and merges
clauses. `report.py` renders the proof when the search cannot find a solution. `solution.py` walks
the requested packages and returns the reachable pins and edges.

The public `nab_resolver.resolver` module coordinates these phases. Integrations supply a provider
there and read selected versions or an incompatibility proof.
