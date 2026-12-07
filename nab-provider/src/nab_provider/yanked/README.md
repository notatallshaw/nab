# Yanked distributions

`files.py` retains withdrawal information on listing records. The ordinary provider filters those
files unless its policy allows them or defers the decision to an admission search.

`catalogue.py` adapts native version and file queries for the generic admission algorithm.
`admission.py` connects the search to the provider so selected files keep their permitting pins.
`search.py` builds one search from the target's requirements. Its file queries share prepared
metadata, candidate tokens, and a solver round budget. Each query tracks its own decisions.

The reusable admission and file-search machinery lives in `nab-candidates`. This package owns the
native provider's catalogue, metadata, and adoption policy.
