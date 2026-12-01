# Lockfile extras and groups

Nab records the extras and groups a resolve covers and adds selection markers to packages they
reach. The
[pylock specification](https://packaging.python.org/en/latest/specifications/pylock-toml/) defines
how installers evaluate those selections and `default-groups`.

Use `--extras` and `--groups` to choose what to resolve. See
[Choose dependencies and conditions](../how-to/choose-dependencies.md) for examples and
[Dependency selection](selection.md) for flags.

## Selection markers

A package reached only through `--extras cli` carries a `"cli" in extras` condition. A package
reached through several selections carries their alternatives. Packages reached by regular project
dependencies are unconditional unless `base-group` is configured.

In a matrix, Nab combines these conditions with the targets on which each package is needed.
Selecting extras and groups normally makes one joint resolve.
[Declared conflicts](../explanation/conflicts.md) let incompatible selections resolve separately
within one lock.

## Runtime dependency group

Set `base-group` to let an installer select a group without also installing the project's regular
dependencies:

```toml
[tool.nab]
base-group = "base"
```

Nab records the name in `dependency-groups` and conditions those dependencies on its selection. With
no explicit `default-groups`, it also makes `base` the default.

An explicit `default-groups` replaces that implicit default. Include `base` when it should accompany
another default group:

```toml
[tool.nab]
base-group = "base"
default-groups = ["base", "dev"]
```

Without `base-group`, regular dependencies install under every selection. A package reached by both
the base and another group carries both selection alternatives.

## Build requirements group

Set `build-group` to include the project's static `[build-system].requires` alongside its runtime
dependencies:

```toml
[tool.nab]
base-group = "base"
build-group = "build"
```

Nab adds `build` to `dependency-groups` and conditions the build requirements on it. They install by
default only if `default-groups` explicitly includes `build`. `base-group` is required so an
installer can select the two sets separately.

Only the static list is covered. Nab does not invoke the project's backend to collect additional
build requirements. A missing `[build-system]` is an error.

The build and runtime requirements share one version space. Declare a conflict between their group
names when they need incompatible versions; Nab then resolves them separately.

## Names and installer support

`base-group` and `build-group` must differ from each other and from declared dependency-group names.
These synthetic names can appear in `default-groups`, but `--groups` accepts only declared project
groups.

The requirements formats carry no selection markers, so they emit build requirements as ordinary
pins. Use `nab lock --build-requirements` to write a separate build lock when the consumer cannot
select groups. With pip 26.3 or newer, you can select locked extras and named groups at installation
time. See [Use a lock](../how-to/use-the-lock.md).

## Conflict selections

A [declared conflict](../explanation/conflicts.md) lets a lock record alternatives that cannot
install together.

### Shared and base dependencies

A dependency required by every member of a set but not by the base keeps its membership marker, so
it does not install when no member is selected (relevant under `at-most-one`, which permits
selecting none). A base resolve names the deps that install regardless of the selection, which is
how the writer tells the two apart.

When the forks of one environment pin a base dependency at different versions, no single entry can
serve the no-member context; nab stops with `DivergentBaseDependencyError`.

### Combining conflict sets

With two or more sets engaged, each entry names only the sets its package varies over.

If one set pulls a dependency at the same version in every fork of the other sets, its entry has no
clause for those sets. Selecting that member alone installs it. A dependency reached by members of
two sets is selected by either member alone.

A package whose version does depend on the combination keeps the conjunction, and so does anything
that requires it: an entry never fires where one of its own dependencies would not.

### Unselected and shared members

An exclusive set forks only over the members the selection activates. The rest of its declared
members are absent from the lock's `extras` and `dependency-groups` arrays and from every marker, so
a set with an unselected member excludes an entry exactly as one without it would.

A dependency a member shares with a selection outside the set names both in its marker
(`"cpu" in extras or "docs" in extras`), so selecting the member on its own still installs it.

### Installer compatibility

The lockfile stays within PEP 751: the membership markers use the standard `extras` and
`dependency_groups` variables, and each fork's marker negates the other members it was forked
against (`"cpu" in extras and "gpu" not in extras`), so the forks are mutually exclusive in the
markers themselves.

A PEP 751 consumer that never reads `[tool.nab].conflicts` still installs at most one fork; the two
entries cannot collide for a reader. A collision that is *not* covered by a declared conflict still
raises a `DisjointnessError`, with a hint pointing at the `conflicts` key.
