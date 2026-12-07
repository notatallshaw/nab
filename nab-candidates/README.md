# nab-candidates

Resolve Python dependencies from your installer's wheels and source distributions.

- Your finder lists the files compatible with the target.
- Your metadata reader supplies the dependencies of files the search tries.
- The library returns selected files, dependency edges and the pins that permit yanked files.

The library requires Python 3.10 or later and depends on `nab-resolver` and `packaging`. Install
from a nab checkout.

```sh
python -m pip install ./nab-resolver ./nab-candidates
```

The [installer guide](https://nab.readthedocs.io/en/latest/how-to/resolve-package-files.html) shows
how to supply a catalogue and choose between files that share a version.

`resolution` and `file_search` search exact files through a catalogue supplied by the caller.
`admission` checks which pins permit yanked files. These modules work with the catalogue's own
version and range types. `versions` and `release_search` provide the PEP 440 implementation for
Python packages.

A file query assigns integer tokens to file identities. When a host supplies a custom solver factory
to `FileSearchProvider`, the query passes the provider, round limit and token range type to that
factory. This keeps solver decisions and dependency ranges in the same format.

`CandidateIdentity` describes what the file search reads from a candidate. A hashable class with
`package`, `base`, `label` and `yanked` attributes satisfies that protocol. Use `VersionCandidate`
as a starting point for PEP 440 versions.

`records` supplies field comparison, representation, and constructor-based copying for hand-written
records. Use `HashableRecord` when the comparison fields support hashing.
