# Yanked distributions

`files.py` retains withdrawal information on listing records. The ordinary provider filters those
files unless its policy allows them or defers the decision to an admission search.

`catalogue.py` adapts native version and file queries for the generic admission algorithm.
`admission.py` connects the search to the provider so selected files keep their permitting pins.
`search.py` runs the native fallback resolution and reports its outcome.

The reusable admission and file-search machinery lives in `nab-candidates`. This package owns the
native provider's catalogue, metadata, and adoption policy.
