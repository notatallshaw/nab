# Pin a Git or Mercurial dependency

Keep the package name in the project's dependencies. Add a source entry to `pyproject.toml` for the
repository and revision, then run `nab lock`.

## Pinned VCS sources

For Git, replace `<sha>` with the full 40-character commit ID.

```toml
[project]
dependencies = ["my-fork"]

[[tool.nab.vcs-sources]]
name = "my-fork"
url = "git+https://github.com/myorg/my-fork.git@<sha>"
```

To track a Git branch or tag, use its name after `@` and set `require-pin = false` in
`[tool.nab.vcs]`. Each resolve uses the same commit for that ref across targets.

## Mercurial sources

Use Mercurial 6.3.2 or newer. For a repository you can reach over HTTPS, declare its URL and full
changeset ID.

```toml
[[tool.nab.vcs-sources]]
name = "demo"
url = "hg+https://hg.example.org/team/demo@0123456789abcdef0123456789abcdef01234567"
```

For a local repository, use an absolute `hg+file` URL. Nab refuses embedded credentials, URL
queries, HTTPS redirects, and changesets with subrepositories or links that lead outside the
checkout. It ignores Mercurial configuration inherited from the host or repository and turns off
server clone bundles. The selected changeset and the ancestors needed to pull it are cached locally.
Installers use their own VCS settings when they read the lock.

## Restrict repositories

To restrict the schemes and repository URLs available to a project, set
[`vcs.policy` and its allowlists](../reference/dependency-sources.md#vcs-policy). To refuse VCS
sources altogether, set `policy = "block"` in `[tool.nab.vcs]`.

<a name="default-posture"></a>

## Default VCS policy

These are the defaults when you omit `[tool.nab.vcs]`. Each source must name its repository and
revision:

```toml
[tool.nab.vcs]
policy = "declared"
allowed-schemes = []
allowed-repos = []
require-pin = true
```

## Offline runs

For a remote repository, `nab lock --offline` needs the pinned commit in the clone cache. A branch
or tag still needs a remote lookup, even if a previous lock cached its commit.

For a `git+file` or `hg+file` URL, nab can clone from the filesystem while offline. Git can also
resolve a local branch or tag. This includes paths on mounted network drives.

For dynamic metadata, check [build permissions](../reference/build-policy.md#build-permissions). The
lock records the repository and resolved revision. `nab download` skips VCS entries.
