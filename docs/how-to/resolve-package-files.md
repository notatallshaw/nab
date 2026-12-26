# Resolve Python package files

Use `nab-candidates` to resolve dependencies when your installer already finds wheels and source
distributions. Install both libraries from the root of a nab checkout.

```sh
python -m pip install ./nab-resolver ./nab-candidates
```

| Who              | What they do                                                                                       |
| ---------------- | -------------------------------------------------------------------------------------------------- |
| Your installer   | Filter files for the target, evaluate markers, prepare metadata and install the chosen files.      |
| `nab-candidates` | Rank releases and files, bind extras to their base files and check which pins permit yanked files. |
| `nab-resolver`   | Find compatible choices and backtrack when their dependencies conflict.                            |

## Two installs from one listing

An index offers `viewer` 1.0 and two versions of `renderer`. The `renderer` 2.0 wheel is yanked. The
`viewer` wheel depends on `renderer==2.0`.

| Request       | Result                                                                   |
| ------------- | ------------------------------------------------------------------------ |
| `renderer>=1` | `renderer` 1.9                                                           |
| `viewer`      | `viewer` 1.0 and `renderer` 2.0. The dependency pins the yanked release. |
| `renderer>=2` | No eligible wheel. The request does not pin a release.                   |

## Supply a catalogue

Implement two methods to connect your finder and metadata reader.

1. `read_choices(package)` lists compatible files without preparing them.
2. `read_candidate(candidate)` prepares a file and returns the dependencies active for the target
   and requested extras.

The example uses one compatible wheel per version.

```python
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_candidates.release_search import PythonFileResolution
from nab_candidates.versions import (
    VersionCandidate,
    VersionCandidateCatalogue,
    VersionCandidateMetadata,
    is_pin,
)


class Wheels(VersionCandidateCatalogue[VersionCandidate, VersionCandidateMetadata]):
    files = {"viewer": [("1.0", False)], "renderer": [("2.0", True), ("1.9", False)]}

    def read_choices(self, package):
        return [
            VersionCandidate(package, Version(label), yanked=yanked)
            for label, yanked in self.files.get(package, ())
        ]

    def read_candidate(self, candidate):
        if candidate.package == "viewer":
            pin = Requirement("renderer==2.0")
            return VersionCandidateMetadata(
                {"renderer": pin.specifier.to_range()}, (pin,)
            )

        return VersionCandidateMetadata({}, ())
```

## Run the search

| Input         | Purpose                                                                                               |
| ------------- | ----------------------------------------------------------------------------------------------------- |
| `roots`       | Request packages and supply their allowed versions.                                                   |
| `constraints` | Narrow the version bounds if the search needs a package.                                              |
| `input_pins`  | Retain original exact pins from roots and constraints. Yank admission needs the original declaration. |

Use the same package and extra names in these inputs, listings and dependency metadata.
`VersionCandidate` understands keys such as `renderer[fast]`. If your installer encodes extras
differently, make the candidate's `base` property and the catalogue's `base_name()` agree.

```python
def resolve(text):
    root = Requirement(text)
    catalogue = Wheels(unavailable_reason="wheel metadata is unavailable")
    return PythonFileResolution.from_catalogue(
        catalogue,
        roots={canonicalize_name(root.name): root.specifier.to_range()},
        input_pins=(root,) if is_pin(root) else (),
        constraints={},
        try_live=True,
    ).solve()


assert resolve("renderer>=1").candidates["renderer"].label == "1.9"

solution = resolve("viewer")
assert solution.candidates["renderer"].label == "2.0"
assert solution.edges == (("viewer", "renderer"),)
assert solution.admission_sources["renderer"] == ("viewer==1.0 requires renderer==2.0",)
```

`solve()` returns the selected candidates, roots, dependency edges and reasons for yanked-file
admission. Use `select()` when the installer only needs the candidate mapping.

## How the search widens

```text
 Preferred files              e.g. an installed package or a wheel named by URL
     │ need more choices
     ▼
 Non-yanked releases          use a PEP 440 version for each choice
     │ another file could change the result, or no acceptable plan
     ▼
 Non-yanked files             give each file its own solver identifier
     │ a pin could permit a yanked file, or no acceptable plan
     ▼
 Full file search             prove permission before reading a yanked file
```

- Supply `preferred_candidate` to try installed packages or explicit files first.
- Set `try_live=True` to try non-yanked releases and files before checking yanked files.
- A phase can finish when it finds an acceptable plan. All phases share the round budget and reuse
  prepared metadata.

The release phase treats versions such as `2` and `2.0` as equal. Exact-file search can try their
wheels separately if they have different dependencies. Both searches enforce version bounds.
Exact-file search also makes sure `renderer[fast]` uses the same wheel as `renderer`.

By default, the file search follows the installer's order even when the next file needs a build. For
example, if version 3 conflicts with another requirement, a source archive for version 2 can still
take precedence over a wheel for version 1.

Set `defer_builds=True` to let the file search try the older wheel first after a conflict. This also
enables `try_live`. The trial limits how many alternatives it checks. If it reaches that limit or
needs a different build, it retries with the original file preferences.

Yanked files need an exact pin from a root, a constraint or a selected dependency. If metadata is
missing, the search may be unable to tell whether a yanked file is needed.

## Distinguish two files at one release

Two wheels can share a release number and still declare different requirements. In this listing the
first renderer wheel depends on a package the finder cannot supply. The file search can choose the
second wheel because its filename is part of its identity.

```python
class Wheel(VersionCandidate):
    __slots__ = ("filename",)
    __record_compare_fields__ = ("package", "label", "yanked", "filename")

    def __init__(self, filename):
        super().__init__("renderer", Version("2.0"), yanked=False)
        self.filename = filename


first = Wheel("renderer-2.0-1-py3-none-any.whl")
second = Wheel("renderer-2.0-2-py3-none-any.whl")


class SameRelease(Wheels):
    def read_choices(self, package):
        return (first, second) if package == "renderer" else ()

    def read_candidate(self, candidate):
        if candidate == first:
            backend = Requirement("renderer-backend>=1")
            return VersionCandidateMetadata(
                {backend.name: backend.specifier.to_range()}, ()
            )

        return VersionCandidateMetadata({}, ())


catalogue = SameRelease(unavailable_reason="wheel metadata is unavailable")
requested = Requirement("renderer==2.0")
solution = PythonFileResolution.from_catalogue(
    catalogue,
    roots={"renderer": requested.specifier.to_range()},
    input_pins=(requested,),
    constraints={},
    try_live=True,
).solve()

assert solution.candidates["renderer"] == second
```

## Connect your installer's finder

### Files and metadata

- **Identify each file.** The default identity uses the package, version label and yanked status.
  Include the URL or another file identifier if those fields can describe two different files.
- **Keep extras tied to the same file.** If a candidate subclass takes additional constructor
  arguments, list all its constructor argument names in `__record_init_fields__`. The default
  `base_candidate()` changes only `package`. Override it if the subclass needs a different
  conversion. Make the base metadata readable even for direct files absent from the finder.
- **Keep listings stable.** The catalogue caches listings and prepared dependencies. If the
  installer adds a source to a listing, start a new search with a fresh catalogue.

| Metadata or listing outcome    | What the catalogue does                                 |
| ------------------------------ | ------------------------------------------------------- |
| File is usable                 | Return its active dependencies and original exact pins. |
| File is unusable               | Return `None` from `read_candidate()`.                  |
| File metadata is unavailable   | Return `None` and add the file to `unavailable`.        |
| Project listing is unavailable | Add the name to `missing_listings`.                     |

### Ordering and preparation

| Method                        | When to override it                                                                                                                      |
| ----------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `order_candidate_batch()`     | Use your finder's order within a batch. The default tries newer versions first and preserves input order for equal versions.             |
| `candidate_order_revision()`  | Return a new value when the order for a package changes, so the cache can refresh.                                                       |
| `candidate_prereleases()`     | Return `False` to restrict the listing to finals. To reject an installed or explicit prerelease as well, check it in `read_candidate()`. |
| `allows_metadata_lookahead()` | Return `False` for files that need a build. The solver can still choose the file and prepare it when needed.                             |

Exact-file search also uses root and dependency bounds to rank candidates, including dependencies
that explicitly request prereleases.

### Optional search inputs

| Input                           | Contract                                                                                                                                                                                 |
| ------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `preferred_candidate(package)`  | Return a non-yanked installed or explicit file, or `None`. The file must be preparable before the finder lists it.                                                                       |
| `selection_policy(selected)`    | Return whether the complete plan meets installer policy. The search can check several plans. For checks on a single file, use `read_candidate()`.                                        |
| `exact_dependencies(candidate)` | Return the file identities required by prepared metadata. Supply the dependency ranges as usual.                                                                                         |
| `extend_exact_listings`         | The default allows exact edges to reveal unlisted files. Use `True` if reading other files can introduce a source. Use `False` if the installer refreshes the catalogue after discovery. |
| `max_rounds`                    | Bound solver work across all phases. If you restart after discovering a source, pass the old session's `remaining_rounds` to the new one.                                                |

If you already drive the solver yourself, see
[checking yanked files in a custom search](../explanation/provider-integration.md#check-yanked-files-in-a-custom-search).
