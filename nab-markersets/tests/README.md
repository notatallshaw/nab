# Marker algebra tests

| Directory    | Behavior                                             |
| ------------ | ---------------------------------------------------- |
| `algebra`    | Set operations, factoring, caching and work limits   |
| `partitions` | Marker domains and their cells                       |
| `evaluation` | Prepared marker evaluation and rendering             |
| `rows`       | Environment construction, row covers and truth masks |
| `versions`   | Python version selection and reuse                   |

The root holds compatibility checks, executable documentation examples, and the marker corpus
shared with the project lock-emission tests. Use `nox -s standalone` to run this suite without
the other Nab distributions.
