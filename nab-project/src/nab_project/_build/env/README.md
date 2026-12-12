# Build environments

`environment.py` owns the temporary Python interpreter. It installs the bootstrap wheels and
replaces them if a backend returns additional requirements.

- `requirements.py` resolves for the host interpreter, fetches the selected artifacts and builds an
  sdist when the configured depth permits it. The preparation worker uses this module to fetch
  metadata ahead of a build.
- `installation.py` records installed wheel files so it can remove them before installing a
  replacement set. `wheel_image.py` reuses verified unpacked files for eligible library wheels.
- `_scheme.py` runs in the temporary interpreter to report its install paths.
- `workdir.py` creates scratch directories for the interpreter and nested builds.
