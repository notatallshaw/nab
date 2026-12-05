# Resolve Python package files

Use `nab-candidates` when your installer already has a finder for wheels and source distributions.
From the root of a nab checkout, install the resolver and the candidate library.

```sh
python -m pip install ./nab-resolver ./nab-candidates
```

The example resolves two requests against an in-memory listing.

## What the installer supplies

```text
   Your installer                nab-candidates               nab-resolver
   ──────────────                ──────────────               ────────────
   Roots and constraints ─────►  Candidate search
   read_choices() ────────────►  Available files
   read_candidate() ──────────►  Active dependencies
                                 Version or file ranges ──►  PubGrub search
                                 Compatible choices ◄──────  Selected versions
   Build an install plan ◄─────  Files and dependency edges
```

Keep target compatibility, marker evaluation, file preparation and installation in your installer.
Supply only the dependencies active for the requested environment and extras. Use consistent keys
for packages and extras across roots, constraints, prepared dependencies and candidates.

Nab compares release versions, binds extras to their base file during file search and checks the
original pins that could permit yanked files. The solver propagates those constraints and backtracks
when choices conflict.

Nab's CLI uses `nab-project` to assemble the project targets and write the lock. Its `nab-provider`
supplies the Python package rules and prepared metadata to the same search. An installer with an
existing finder and metadata cache can supply its own catalogue without either package.

## Two installs from the same index

Suppose an index offers `renderer` 1.9 and marks its 2.0 wheel as **yanked**. The only release of
`viewer` requires `renderer==2.0`.

```text
Requested                       Selected
renderer>=1                     renderer 1.9
viewer                          viewer 1.0
                                └── renderer 2.0 (yanked)
```

An exact pin from the user or a selected dependency can permit a yanked file. Here the solution for
`viewer` explains which dependency supplied that pin. A request for `renderer>=2` alone would have
no eligible file.

## Supply a catalogue

This catalogue has one compatible wheel per version. In an installer, `read_choices()` would consult
the finder and `read_candidate()` would read the chosen wheel's metadata.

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

    @staticmethod
    def base_name(package):
        return canonicalize_name(package)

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

A root requirement asks the solver to include a package. A constraint narrows the allowed versions
if the package is needed. Pass exact pins from both inputs alongside their ranges. A range alone can
lose the distinction between an exact pin and other declarations with the same bounds. The catalogue
uses `VersionRange` and normalizes the project name in each pin. Implement `base_name()` for the
keys your finder uses. The default `VersionCandidate` supports keys like
`renderer[fast]`. If you use a different encoding for extras, override the
candidate's `base` property to agree with your catalogue's `base_name()`.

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

The preferred-file trial runs when the caller supplies a preference callback. Set `try_live=True` to
enable the two non-yanked trials. A trial can finish the install as soon as it finds an acceptable
plan. The phases share the round limit and reuse prepared metadata from the catalogue.

For example, two wheels labelled `2` and `2.0` have equal PEP 440 versions but may have different
dependencies. The release trial considers one file for that version. If another file could change
the result, the file search can choose the two wheels independently. A request for `renderer[fast]`
stays tied to the file selected for `renderer`.

In the full search, a root, a constraint, or a dependency of a selected file can permit a yanked
file. A pin seen in the metadata of a discarded candidate does not authorize the file. Missing
metadata can leave the permission check inconclusive.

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

## Use your installer's files

- `VersionCandidate` distinguishes the package, version label and yanked status. If two files with
  the same values have different sources or dependencies, include the artifact in your candidate
  identity. Override `base_candidate()` if stripping extras needs to carry additional identity
  fields, such as the wheel URL, across to the base candidate. This callback binds an extra to
  the base of the same file, including a file supplied directly by URL. The file search can use
  that base identity without looking it up in a second listing. Apply any file eligibility
  checks when supplying the extra and keep preparing its base metadata supported.
- Keep file listings stable for one resolution. The catalogue caches the listing and each prepared
  candidate's dependencies. If a newly discovered source changes the available files, start a new
  resolution with a fresh catalogue.
- Return `None` from `read_candidate()` when the metadata rules out that file. If the metadata could
  not be read, also add the candidate to `unavailable`. If a project listing is missing, add its
  name to `missing_listings`. This lets the resolver report when it lacks the evidence to rule out a
  file.
- Override `order_candidate_batch()` to apply the finder's ordering within a batch. The default
  tries newer versions first and preserves the finder’s order for equal versions.
  Exact-file search uses requirements from the roots and selected parents when ranking candidates,
  including a dependency that explicitly requests a prerelease.
- Return `False` from `allows_metadata_lookahead()` for a file that needs a source build. The
  release trial can still select and prepare that file within its solver round budget.

### Supply installed choices and installer policy

- Pass `preferred_candidate(package)` to offer a non-yanked installed file or explicit source before
  the full listing is needed. Return `None` when there is no preferred file. The preferred trial can
  call `read_candidate()` before `read_choices()`, so the candidate must carry enough information to
  prepare its metadata.
- Return `False` from `candidate_prereleases(package)` to offer only final releases from the
  listing. An installed prerelease or an explicitly named wheel can still satisfy a requirement, as
  with pip's `--only-final`. To reject prereleases from those sources too, return `None` from
  `read_candidate()` for a disallowed version before fetching or building its metadata.
- Pass `selection_policy(selected)` when checks such as source authorization need the complete
  reachable plan. Return whether the installer accepts those files. The solver may call the policy
  with several plans as it backtracks. Use `read_candidate()` for decisions the installer can make
  about a single file.
- Pass `exact_dependencies(candidate)` when prepared metadata binds a dependency to a particular
  file, such as the base wheel required by an extra. Return those file identities in addition to
  supplying the ordinary dependency ranges. The search uses the identities when equal versions alone
  cannot express the binding.
- Pass `max_rounds` to bound the total solver work for successive trials. If the installer discovers
  a new source and starts over, pass the old session's `remaining_rounds` into the new one. A limit
  error or incomplete metadata can leave the result unresolved.

If you already drive the solver yourself, see
[checking yanked files in a custom search](../explanation/provider-integration.md#check-yanked-files-in-a-custom-search).
