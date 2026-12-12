# Lock package projection

The writers receive one set of resolved pins per target. `projection.py` groups compatible pins and
artifacts into package rows, completes dependency references, and checks coverage and disjointness
before serialization.

- `forks.py` works out which optional dependencies and groups activate each package row.
- `markers.py` combines installation conditions and checks that simplifying a marker preserves its
  meaning across the declared environments.
- `artifacts.py` turns the selected pin and its files into the fields a lock writer needs.

`pylock.py` writes the PEP 751 document. The native writers use the same package projection through
`native/projection.py`.
