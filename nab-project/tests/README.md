# Project tests

These suites exercise how nab-project turns project inputs into a lock or a download.

| Directory         | Behavior                                              |
| ----------------- | ----------------------------------------------------- |
| `inputs`          | Project, script and workspace declarations            |
| `sources`         | Local, archived and VCS source trees                  |
| `builds`          | Backend hooks, build metadata and installed wheels    |
| `retrieval`       | Index routing, prefetch and downloads                 |
| `resolution`      | Resolver calls, target partitions and diagnostics     |
| `lockfiles`       | Lock formats, projection, validation and reuse        |
| `yanking`         | Resolution with withdrawn files                       |
| `universal`       | Locking and build metadata across target environments |
| `property_python` | Generated checks for Python resolution and locks      |
| `benchmark`       | Benchmark tooling and scenario checks                 |

The root holds shared fixtures and checkout-wide tests. The `data` directory holds reusable backend
fixtures and sample lock data. Run the suite with `nox -s tests -- project`.
