# nab-candidates

Use `nab-candidates` when your installer already finds Python package files and reads their
metadata. Your finder supplies the files compatible with the requested Python and platform. The
library requests their dependency metadata as needed and chooses a compatible set. Your installer
can then fetch and install the selected files.

Nab uses this search when locking a project that may need a yanked file. The standalone library
requires Python 3.10 or later and depends on `nab-resolver` and `packaging`. Install it from a nab
checkout with

```sh
python -m pip install ./nab-resolver ./nab-candidates
```

## Two installs from the same index

Suppose an index offers `renderer` 1.9 and marks its 2.0 wheel as **yanked** (withdrawn). The only
release of `viewer` requires `renderer==2.0`.

```text
Requested                       Selected
renderer>=1                     renderer 1.9
viewer                          viewer 1.0
                                └── renderer 2.0 (yanked)
```

An exact pin from the user or a selected dependency can permit a yanked file. Here the solution for
`viewer` explains which dependency supplied that pin. A request for `renderer>=2` alone would have
no eligible file.

Follow
[Resolve Python package files](https://nab.readthedocs.io/en/latest/how-to/resolve-package-files.html)
to supply a catalogue and read the selected files, dependencies and reasons for allowing a yanked
file.
