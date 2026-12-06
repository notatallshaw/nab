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
