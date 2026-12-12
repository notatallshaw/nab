# Build backend fixtures

The build tests copy these PEP 517 hooks into temporary projects or source archives. They run inside
the build environment and use only the standard library.

| File                  | Inputs and outputs                                                                                                                          |
| --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- |
| `project_backend.py`  | Reads optional `backend-settings.json` for hook results and imports. Emits project metadata or a metadata-only wheel.                       |
| `metadata_backend.py` | Copies the optional `metadata-payload` as `METADATA`, preserving malformed bytes when supplied.                                             |
| `sdist_backend.py`    | Reads the release identity, wheel tag, and Python requirement from `backend-settings.json`. Uses `wheels.py` to build an installable wheel. |

The Python fallback tests opt in to reading the required Python range from the environment so they
can change the backend's answer while keeping the source archive identical.

`cache_backend.py` records each metadata build's version. The cache tests use `cache-backend.json`
to select inputs from the source tree, keep the build log outside that tree, or change a source file
during a build.

`inspect_installation.py` runs in a build interpreter to read installed metadata and verify imports.
The two `wheel_payload` modules let a replacement test distinguish the current source from bytecode
cached before the replacement.

`versioned_demo/` is the project used by the opt-in PyPI test. Hatchling reads its version from the
package source and writes it to wheel metadata.
