# Source builds

The public entry points live in `nab_project.build_backend`. Callers that resolve dependencies first
check the source's metadata and build policy. A direct archive can combine its static `PKG-INFO`
dependencies with the Python requirement in its bundled `pyproject.toml`. A mutable local checkout
must supply its own current metadata.

| Module        | Responsibility                                                                             |
| ------------- | ------------------------------------------------------------------------------------------ |
| `pyproject`   | Read the source manifest, convert static project fields and validate backend declarations. |
| `remote`      | Fetch the selected registry sdist, verify its hash and build it in temporary storage.      |
| `runner`      | Call the PEP 517 hooks and read the resulting metadata file.                               |
| `metadata`    | Interpret fresh and cached build output with the provider's core metadata parser.          |
| `wheel_image` | Install and verify cached wheel files in fresh build environments.                         |
| `env`         | Resolve for the host interpreter, install build wheels and enforce the nested-build depth. |
| `_scheme`     | Read install paths from the new interpreter using only its standard library.               |
| `preparation` | Fetch verified inputs for upcoming local builds while the current backend runs.            |
| `cache`       | Read and write backend metadata for source identities eligible for reuse.                  |
| `source_tree` | Fingerprint the inputs to an explicitly cacheable local build.                             |

The runner uses `get_requires_for_build_wheel` after installing the declared requirements. A new
requirement can change a package already installed, so the environment replaces the complete
resolution before the next hook. A backend with no metadata hook still works through `build_wheel`.
A nested build that supplies an installable dependency always produces a wheel.

The build-runner tests use real in-tree backends and local indexes. The archive tests cover static
metadata and build permissions. The preparation tests exercise the separate fetch process.
