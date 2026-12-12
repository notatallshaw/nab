# Resolver tests

| Directory     | Behavior                                                   |
| ------------- | ---------------------------------------------------------- |
| `search`      | Candidate choices, propagation, backtracking and solutions |
| `ranges`      | Set operations, decision ranges and stable hashing         |
| `providers`   | Provider integration and conformance                       |
| `diagnostics` | Proofs and failure reporting                               |
| `property`    | Generated checks for search, range and provider invariants |

The root holds shared fixtures and checks for the documented API, imports and benchmark harness. Run
the resolver suite with `nox -s tests -- resolver`.
