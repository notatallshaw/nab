# Provider tests

The suites follow the provider's responsibilities. Use the directory for the behavior a test
observes.

| Directory                 | Behavior                                             |
| ------------------------- | ---------------------------------------------------- |
| `selection`               | File and release choices, including yanked releases  |
| `targets`                 | Python compatibility, wheel tags and target matrices |
| `requirements`            | Requirements, markers, groups and extras             |
| `metadata`                | Release metadata, policy and overrides               |
| `listings`                | Index records, caches, hashes and cutoffs            |
| `sources`                 | VCS, archives and source builds                      |
| `resolution`              | Resolver integration, lookahead and prefetch         |
| `diagnostics`             | Provider errors, remedies and reporting              |
| `packaging_compatibility` | Packaging semantics used by the provider             |
| `property`                | Generated tests for provider invariants              |

The root holds shared fixtures and tests for provider imports, records and test helpers.

Run the provider suite with `nox -s tests -- provider`.
