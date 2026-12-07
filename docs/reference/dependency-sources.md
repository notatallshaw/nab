# Dependency sources

## VCS policy

`[tool.nab.vcs]` controls whether nab clones a VCS URL. The default `"declared"` policy permits the
exact source selected by a `[[tool.nab.vcs-sources]]` entry.

To pin a root VCS requirement, put the package name in the dependency list and its URL in
`[[tool.nab.vcs-sources]]`. A direct URL written as `pkg @ git+https://...` still triggers policy
validation when the resolver reaches it. Resolving a VCS URL requires a source-table entry. Excluded
markers and unrequested extras skip those checks. See
[Pin a Git or Mercurial dependency](../how-to/vcs.md).

| `vcs.policy`         | Which declared sources nab may use                               |
| -------------------- | ---------------------------------------------------------------- |
| `declared` (default) | The repository named in each source entry                        |
| `allow`              | Repositories matching both `allowed-schemes` and `allowed-repos` |
| `block`              | None, including cached checkouts                                 |

Git accepts `git+https`, `git+ssh`, `git+http`, `git+git` and `git+file`. Mercurial accepts
`hg+https` and `hg+file`. The repository prefix excludes `git+` or `hg+`.

For example, permit pinned commits from one HTTPS repository prefix:

```toml
[tool.nab.vcs]
policy = "allow"
allowed-schemes = ["git+https"]
allowed-repos = ["https://github.com/me/x"]
require-pin = true
```

## Local checkouts as sources

`[[tool.nab.local-sources]]` treats a directory on disk as the only candidate for the named package.

[Declare a local checkout](../how-to/local-sources.md) for a project example.

`editable` defaults to `false`; set it to `true` to record a PEP 660 editable install. Discovered
workspace members instead default to editable; see [Lock a workspace](../how-to/workspaces.md).
`subdirectory` locates the package below `path` in a monorepo.

Reading static metadata from a local pyproject.toml works at every `build-policy` level. If that
metadata is missing or dynamic, nab can invoke the checkout's backend only with
`build-policy = "build-local"` or `"build-remote"`. See [Build policy](build-policy.md) for the
metadata requirements. Targets that permit a build of the same local checkout share its backend
metadata for one resolve. Running the resolver again picks up changes to the checkout or its build
environment by default.

Set `cache-built-metadata = true` on a local source to reuse its dynamic metadata across online
locks. Nab checks build permission and fingerprints the files below `path`, including ignored files
and Git data stored there. Symlinks contribute their link text. If the backend reads files outside
`path`, depends on file timestamps, or uses a different build environment, clear the result with
`nab cache clear build-metadata`.

Keep the cache outside `path`. For a monorepo, declare the checkout root as `path` and the package
as `subdirectory`. Nab falls back to a build when it cannot fingerprint the tree or when the Git
directory belongs to a linked worktree outside the tree.

## Pinned VCS sources

`[[tool.nab.vcs-sources]]` pins a package to a VCS URL. An explicit `vcs.policy = "block"` refuses
both new clones and cached checkouts.

With `vcs.policy = "allow"`, the scheme must be in `vcs.allowed-schemes` and the repository in
`vcs.allowed-repos`. Pins take a full 40-character hexadecimal commit or changeset ID. Git permits
floating revisions with `vcs.require-pin = false`. Both allowlists are empty by default.

Reading static metadata works at any `build-policy`. If that metadata is missing or dynamic, nab
needs `build-policy = "build-remote"` to invoke the clone's backend; see
[Build policy](build-policy.md).

[Pin a Git or Mercurial dependency](../how-to/vcs.md) for a project example.

## Archive sources

`[[tool.nab.archive-sources]]` pins a package to a direct `.tar.gz` URL. The URL fragment must carry
a `sha256` (or `sha384`/`sha512`) hash; nab downloads the archive, verifies it against the hash, and
fails the resolve on a mismatch.

[Declare a hash-pinned archive](../how-to/archive-sources.md) for a project example.

Only `.tar.gz` source archives are supported; other formats are refused. A `&subdirectory=` fragment
selects a package below the archive root. Static metadata works at every policy, but a backend needs
`build-policy = "build-remote"`; see [Build policy](build-policy.md).

The URL's own scheme applies: `file://` reads from disk and every other archive uses HTTP. The
extracted tree is cached with its verified hashes and can be reused offline. A new hash triggers
another download.

Nab chooses static metadata based on the selected source tree.

- An archive subdirectory uses its own project metadata.
- At the archive root, a standard sdist's top-level `PKG-INFO` supplies the package name, version,
  Python requirement, dependencies, and extras when Core Metadata 2.2 or later declares those fields
  static.
- When only `Requires-Python` is dynamic in `PKG-INFO`, the bundled `[project]` table can provide
  that value. An omitted `requires-python` permits any Python version unless the table marks it
  dynamic.

To combine `PKG-INFO` with `[project]`, the project must match the archive version or declare it
dynamic. The project must declare the corresponding fields dynamic when `PKG-INFO` includes
dependencies or extras, and its own dependency and extra lists must be empty. If the static sources
do not meet those conditions, nab follows the configured build policy.

## Repeatable source builds

Add `cache-built-metadata = true` to a VCS or archive source entry to reuse its generated metadata
across locks. The default is `false`. Nab checks the resolved commit or archive hashes and the
selected subdirectory before reuse. Dynamic metadata still requires `build-policy = "build-remote"`.

Use this option when the backend produces the same package metadata on the same host Python. If a
build requirement, environment variable or external file changes that result, run
`nab cache clear build-metadata` before resolving again.
