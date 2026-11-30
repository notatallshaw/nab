# Yanked releases

Yanked files have been withdrawn by their publisher. nab normally skips them, but an exact pin can
allow them. The
[file-yanking specification](https://packaging.python.org/en/latest/specifications/file-yanking/)
defines the index signal; the rules below describe Nab's selection.

Suppose `lib==1.2` is yanked and `lib==1.1` is not:

| Requirement      | Result                                       |
| ---------------- | -------------------------------------------- |
| `lib>=1`         | Uses `1.1`.                                  |
| `lib==1.2`       | Can use the yanked `1.2`.                    |
| `lib==1.*`       | Skips `1.2`; a wildcard is not an exact pin. |
| `lib>=1.2,<=1.2` | Fails; a range is not an exact pin.          |

The pin can come from your requirements, a selected dependency, or a constraint on a required
package. Pins for inactive extras or other environments do not apply.

During this search Nab uses the requirements of the selected parents to rank prereleases. For
example, a requirement of `lib>=1rc1` admits a later prerelease of `lib` when a different package
needs a yanked file.

## Dependencies and alternatives

For example, a project can request a yanked release explicitly:

```toml
[project]
dependencies = ["lib==1.2"]
```

If `app==2` requires yanked `lib==2`, nab can keep that combination even when older `app==1` would
use non-yanked `lib==1`. When a requirement matches only yanked files, nab checks already selected,
reachable packages for an exact pin. An active extra can supply that pin.

During highest-version resolution, backtracking can narrow a dependency to withdrawn files even when
its selected parents still allow a known live release. Nab can reconsider those choices. Before
accepting the live solution, it checks the requirements and metadata it inspected for an exact pin
that could allow a withdrawn file.

A pin from a parent that has yet to be selected can still go undiscovered. In that case, repeat the
pin in your project.

```toml
[project]
dependencies = ["app==2", "lib==2"]
```

For independently requested packages, nab prefers a working non-yanked file. For example, you
request `lib==1` and `tools`. If the non-yanked `lib` file needs `tools==1`, nab prefers that over
`tools==2` with a yanked `lib` file. Explicit pins still apply.

If matching non-yanked files cannot satisfy the dependencies, nab may use an allowed yank. Missing
offline metadata does not establish that failure.

A warning shows which requirement allowed the yank and the publisher's reason, when provided.
Yanking applies to individual files, so results can differ by platform or between wheels and source
archives.
