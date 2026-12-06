# Source archives

Index clients and project builds use the same archive readers. Call `verify_sdist_hash` when a
listing or lock supplies the expected digest. Select the read operation by what you need from the
archive.

| Module       | Responsibility                                                                                 |
| ------------ | ---------------------------------------------------------------------------------------------- |
| `sdist.py`   | Check the published digest and read `PKG-INFO` and `pyproject.toml` from the same source root. |
| `files.py`   | Read named UTF-8 declarations by source-relative path without unpacking the tree.              |
| `extract.py` | Unpack the source tree into a caller-owned directory and return the build root.                |

`read_sdist_metadata` returns `None` for an unreadable archive. A readable archive can return a pair
of missing values, which the index cache can reuse. `extract_sdist_archive` uses the tar data filter
and checks ZIP destinations before writing. A single enclosing directory becomes the build root.
