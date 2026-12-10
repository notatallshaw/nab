# Index tests

These suites follow the paths that fetch and store package files.

| Directory    | Behavior                                                          |
| ------------ | ----------------------------------------------------------------- |
| `client`     | Local and remote Simple API listings, links and metadata sidecars |
| `transports` | HTTP backends, retries and transport lifecycle                    |
| `cache`      | Atomic writes, checked reads and listing records                  |
| `artifacts`  | Archive metadata and wheel range reads                            |
| `urls`       | Local file URLs and joining references                            |
| `vcs`        | Git and Mercurial checkouts                                       |
| `property`   | Generated tests for parsers and cache behavior                    |

The root holds shared test helpers and the HTTP backend check used by the distribution build. Run
the whole project workspace with `nox -s tests -- project` to include these tests.
