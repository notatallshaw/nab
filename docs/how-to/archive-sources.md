# Use a direct archive source

Declare a `.tar.gz` archive when one package must resolve from a fixed URL instead of an index.

## Declare and lock the source

Name the package as a project dependency, then map it to the archive:

```toml
[project]
dependencies = ["my-fork"]

[[tool.nab.archive-sources]]
name = "my-fork"
url = "https://example.com/my-fork-1.0.tar.gz#sha256=<hex>"
```

Replace `<hex>` with the archive's digest, then run `nab lock`. A digest mismatch stops the resolve.
See [archive sources](../reference/dependency-sources.md#archive-sources) for supported hashes and
offline use.

## Select a subdirectory

For a package below the archive root, add `subdirectory` to the same fragment:

```toml
[[tool.nab.archive-sources]]
name = "my-fork"
url = "https://example.com/monorepo-1.0.tar.gz#sha256=<hex>&subdirectory=packages/my-fork"
```

## Set the build policy

If the archive needs a backend to supply metadata, allow a build for this package:

```toml
[tool.nab.packages.my-fork]
build-policy = "build-remote"
```

For a target matrix, check the
[additional requirements for host builds](../reference/build-policy.md#declared-targets-and-host-builds).
