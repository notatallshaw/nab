# Metadata overrides

Use a metadata override when a package's published metadata is wrong, missing, or cannot be built.
Nab trusts the values you supply.

| Field             | Replacement for the selected versions |
| ----------------- | ------------------------------------- |
| `dependencies`    | Complete list of runtime requirements |
| `requires-python` | Python version specifier              |
| `provides-extra`  | Complete list of extra names          |

Overlapping version ranges can set different fields. If two entries set the same field, their ranges
must be disjoint.

## `dependencies`

Each list item is a PEP 508 requirement and can include extras, markers, or version specifiers. The
selector key takes a package name and an optional version specifier.

```toml
# Replace chumpy's declared runtime deps for every version.
[tool.nab.packages.chumpy]
dependencies = ["numpy>=1.8.1", "scipy>=0.13.0", "six>=1.11.0"]

# Version-scoped: only versions <= 1.0.
[tool.nab.packages."broken-pkg <= 1.0"]
dependencies = ["requests>=2"]

# The many-package form.
[[tool.nab.package-rules]]
match = ["some-pkg <= 2.0"]
dependencies = ["requests>=2"]
```

Set `dependencies = []` to remove all runtime requirements.

```toml
# Resolve broken-pkg <= 1.0 with no runtime dependencies at all.
[tool.nab.packages."broken-pkg <= 1.0"]
dependencies = []
```

Omit the key to keep the published dependency list. An empty list still counts when checking for
[overlapping overrides](package-policy.md).

## `requires-python`

`requires-python` is a
[version specifier](https://packaging.python.org/en/latest/specifications/version-specifiers/) that
replaces the package's declared Python requirement for the selected versions. A bare version like
`"3.13"` is rejected (it is not a specifier); write `">=3.13"` or `"==3.13"`.

```toml
[tool.nab.packages.flask]
requires-python = ">=3.6"
```

The override applies at the point that filters candidates by Python, so it both widens and narrows:

- Widen: a package that declares `>=3.10` but actually runs on `3.9` can be admitted for a `3.9`
  resolve with `requires-python = ">=3.9"`.
- Narrow: a package that declares `>=3.6` can be held to `>=3.11` so older Pythons reject it.

The override uses the same comparison as a declared `Requires-Python` value. That comparison is made
at the language version: a micro segment neither admits a target nor excludes one, so `>=3.13.2`,
`==3.13.4` and `==3.13.*` all admit a 3.13 target, while `!=3.13` excludes every 3.13 interpreter.

An empty string (`requires-python = ""`) removes the Python requirement and admits every target.

For an index pin, the lock records the overridden specifier. A PEP 751 installer checks it against
its actual interpreter, including the patch version. A local-path or VCS pin has no
`requires-python` field, but nab still uses the override for its Python check.

## `provides-extra`

`provides-extra` replaces the selected versions'
[extra names](https://packaging.python.org/en/latest/specifications/core-metadata/#provides-extra-multiple-use),
normalized before use.

```toml
[tool.nab.packages.flask]
dependencies = ["werkzeug>=0.14", "click>=5.1 ; extra == 'dotenv'"]
provides-extra = ["dotenv"]
```

| Override                                             | Extras nab recognizes                               |
| ---------------------------------------------------- | --------------------------------------------------- |
| `provides-extra` is set                              | The listed names. An empty list declares no extras. |
| `dependencies` is set and `provides-extra` is absent | None                                                |
| Neither field is set                                 | The package's published extras                      |

Nab evaluates markers for these extras using replacement `dependencies` if supplied, or the
artifact's `Requires-Dist` otherwise.

A missing extra matters only when a dependency requests it. The default extras policy rejects a
direct request such as `flask[async]`. If another package requests the extra, nab warns and proceeds
without that extra's dependencies. Under the provider's backtracking policy, a transitive request
skips versions that lack the extra.

## Skip-fetch: resolving without the artifact

Setting `dependencies` lets nab calculate dependencies from the override without fetching or
building the matching release's metadata. This works for packages that require a build to discover
their dependencies, including under `build-policy = "never"`.

```toml
# Resolve a dynamic-metadata, sdist-only package without building it.
[tool.nab.packages.legacy-pkg]
dependencies = ["numpy>=1.8.1"]
```

Nab still reads the index listing for file hashes, upload times, and Python compatibility.
`dist-policy` still filters files. For example, `wheel-only` excludes an sdist-only package even
when an override supplies its dependencies. `trust-unverified-deps` applies when nab reads source
metadata. If you override only `requires-python`, nab still reads metadata for dependencies.

## Scope and the per-index rule

These are per-package fields with no per-index form: an index serves many packages, so a single
dependency list, Python requirement, or extra set for all of them is meaningless. Writing any of
them under `[tool.nab.index.<name>]` is rejected.

A metadata override annotates versions already reached; it never introduces one. An unmatched
version or unvisited package does nothing. Local, VCS, and archive sources need a bare-name override
because their version is unknown until materialisation.
