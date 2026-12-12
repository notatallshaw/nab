# Reason about markers

`nab-markersets` represents a PEP 508 marker as a set of environments. Use it to check whether two
markers can apply together, whether one implies another, or whether a marker can ever apply.

Install it with `pip install nab-markersets`. Create a set with `MarkerSet.from_marker()`,
`MarkerSet.full()` or `MarkerSet.empty()`. Combine sets with `&` for intersection, `|` for union,
`~` for complement and `-` for difference.

| Question                                          | Method                                                               |
| ------------------------------------------------- | -------------------------------------------------------------------- |
| Can both markers apply to one environment?        | `left.is_disjoint(right)` returns `True` when it proves they cannot. |
| Does every environment in `left` satisfy `right`? | `left.is_subset(right)`                                              |
| Do the markers select the same environments?      | `left.equivalent(right)`                                             |
| Can the marker ever apply?                        | `is_empty()` can prove that it cannot.                               |
| Which concrete environment satisfies it?          | `witness()`                                                          |

## Check whether two markers can both apply

A lock that lists a package twice has to narrow to one entry at install time, so the two rows'
markers must not overlap.

```pycon
>>> from nab_markersets.markersets import MarkerSet
>>> linux = MarkerSet.from_marker('sys_platform == "linux"')
>>> windows = MarkerSet.from_marker('sys_platform == "win32"')
>>> linux.is_disjoint(windows)
True
```

`is_empty()` and `is_full()` test contradictions and tautologies.

```pycon
>>> MarkerSet.from_marker('python_version < "3.8" and python_version >= "3.12"').is_empty()
True
>>> MarkerSet.from_marker('python_version >= "3.8" or python_version < "3.8"').is_full()
True
```

## Check whether one marker implies another

Implication is subset: every environment the first selects, the second selects too.

```pycon
>>> supported = MarkerSet.from_marker('python_version >= "3.11"')
>>> MarkerSet.from_marker('python_version >= "3.12"').is_subset(supported)
True
>>> MarkerSet.from_marker('python_version >= "3.9"').is_subset(supported)
False
```

## Compare two forms of one marker

`==` compares expression structure. Use `equivalent` to check whether two marker sets select the
same environments.

```pycon
>>> short = MarkerSet.from_marker('python_version >= "3.11"')
>>> full = MarkerSet.from_marker('python_full_version >= "3.11"')
>>> short.equivalent(full)
False
```

`witness` returns an environment in the set. Here `python_version` truncates 3.11.dev0 to "3.11", so
the short marker holds on a pre-release the long one excludes.

```pycon
>>> (short & ~full).witness()["python_full_version"]
'3.11.dev0'
```

## Python versions

Python environments cannot have a nonzero epoch, a post release or more than three release
components. `python_full_version` can carry prerelease, development and local suffixes;
`python_version` is its unqualified major.minor. `evaluate` and `restrict` reject unsupported Python
values with `ValueError`. Legacy source-build versions ending in `+` are repaired to `+local` before
validation.

Comparison literals still follow PEP 440: `python_full_version < "1!0"` holds for every supported
Python version, while `python_full_version >= "1!0"` selects none.

## Restrict known variables

`restrict` substitutes the variables you name and leaves the rest.

```pycon
>>> both = MarkerSet.from_marker('sys_platform == "linux" and python_version >= "3.11"')
>>> both.restrict({"sys_platform": "linux"}).to_marker_string()
'python_version >= "3.11"'
>>> both.restrict({"sys_platform": "win32"}).is_empty()
True
```

For a CPython target, `with_cpython_implementation_version()` evaluates conditions on
`implementation_version` using `python_full_version`. On other interpreters the two versions can
differ.

## Make a marker smaller

`simplify(within=...)` removes conditions already guaranteed by the environments in `within`. Pass
the environments your project supports; the result may differ outside that set.

```pycon
>>> wide = MarkerSet.from_marker(
...     'python_version == "3.10" or python_version == "3.11"'
...     ' or python_version >= "3.10" and platform_system != "Linux"'
... )
>>> supported = MarkerSet.from_marker('python_version >= "3.9" and python_version < "3.12"')
>>> wide.simplify(within=supported).to_marker_string()
'python_version >= "3.10"'
```

With `MarkerSet.full()` as `within`, simplification assumes no project-specific restrictions. The
result may be longer than the input.

## Write a set back out

| Set                                 | `to_marker_string()` result                     |
| ----------------------------------- | ----------------------------------------------- |
| All environments                    | `None`, meaning the requirement needs no marker |
| No environments                     | Raises `UnserializableMarkerSet`                |
| A nonempty set that fits in PEP 508 | The marker text                                 |
| A set PEP 508 cannot express        | Raises `UnserializableMarkerSet`                |

`simplify()` can also raise `UnserializableMarkerSet` when factoring exposes a complement the
grammar cannot express. Both methods raise `IntractableMarkerSet` if the check exceeds its work
budget.

```pycon
>>> MarkerSet.full().to_marker_string() is None
True
>>> from nab_markersets.errors import UnserializableMarkerSet
>>> try:
...     (~MarkerSet.from_marker('python_version >= "3.11"')).to_marker_string()
... except UnserializableMarkerSet as exc:
...     print(exc)
no marker string spells the complement of python_version >= "3.11"
```

## Extras and dependency groups

`extra`, `extras` and `dependency_groups` hold a set of names, not one name, so `extra == "gpu"` is
a membership test. Two extras are not mutually exclusive: asking for `pkg[cpu,gpu]` makes both true.

```pycon
>>> MarkerSet.from_marker('extra == "cpu"').is_disjoint(
...     MarkerSet.from_marker('extra == "gpu"')
... )
False
>>> not_gpu = MarkerSet.from_marker('extra != "gpu"')
>>> not_gpu.evaluate({"extra": frozenset({"cpu", "gpu"})})
False
```

Names are PEP 685 normalised on both sides.

## Share work across decisions

A `DecisionStore` reuses work across marker checks without changing their results. Create one for an
operation and discard it when that operation finishes. Do not share it across threads.

```pycon
>>> from nab_markersets.markersets import DecisionStore
>>> store = DecisionStore()
>>> linux.is_empty(store=store), linux.is_full(store=store)
(False, False)
```

## Evaluate against one environment

`evaluate` takes a whole environment, so a marker naming a variable the environment omits raises
rather than guessing. `default_environment()` does not supply `extra`, and the empty set is what "no
extras requested" means.

```pycon
>>> from packaging.markers import default_environment
>>> here = dict(default_environment(), extra=frozenset())
>>> MarkerSet.from_marker('extra == "gui"').evaluate(here)
False
```

## List the variables a marker names

`variable_names()` reads the marker's syntax without checking which environments satisfy it.

```pycon
>>> from nab_markersets.markersets import variable_names
>>> sorted(variable_names('sys_platform == "linux" and python_version >= "3.11"'))
['python_version', 'sys_platform']
```

## When a marker is too complex

Every decision runs under a cell budget and raises rather than hanging.

```pycon
>>> from nab_markersets.errors import IntractableMarkerSet
>>> axes = "os_name sys_platform platform_machine platform_system".split()
>>> def clause(axis):
...     return " or ".join(f'{axis} == "v{i}"' for i in range(18))
>>> many_axes = MarkerSet.from_marker(" and ".join(f"({clause(a)})" for a in axes))
>>> try:
...     many_axes.is_empty()
... except IntractableMarkerSet:
...     print("too wide to decide")
too wide to decide
```

Call `restrict` with known variable values before checking the set to reduce the combinations nab
must examine.

## Limits of emptiness checks

`is_empty` checks representative environments. For `python_version`, `python_full_version`,
`platform_release` and `implementation_version`, it evaluates substring tests independently of
version comparisons. It can therefore miss a contradiction such as:

```pycon
>>> MarkerSet.from_marker(
...     'python_version == "3.9" and "9" not in python_version'
... ).is_empty()
False
```

For string variables such as `os_name`, `is_empty` checks substring and equality conditions together
and detects the contradiction:

```pycon
>>> MarkerSet.from_marker('os_name == "posix" and "posix" not in os_name').is_empty()
True
```

`is_empty()` returning `True` proves the set is empty. In cases like the first example, `False`
leaves emptiness unresolved. Use `witness()` to look for a concrete environment that satisfies the
marker. Use `evaluate()` to check an environment you already have. If `witness()` returns `None`,
use `is_empty()` to find out whether emptiness is proven.

## The supported API

To emit a PEP 508 condition from markers you already have, use `union_markers` for alternatives and
`intersect_markers(marker, *conditions)` to add conditions to an optional marker. An absent marker
represents an unconditional alternative. These operations preserve the expression and need no search
over possible environments.

`factor_membership_marker` shortens a single set variable's disjunction of conjunctions without
enumerating its truth table. It verifies the serialized clauses independently and returns the
original text for other shapes or bounded refusals. Use `MarkerSet.simplify` for environment-aware
simplification.

The supported API is the module paths below. Everything else in the package is internal and may be
renamed or relocated in any release.

```text
nab_markersets.conversions  MarkerSetCache, PreparedMarkerSets
nab_markersets.errors       IntractableMarkerSet, UnserializableMarkerSet
nab_markersets.marker_syntax  extra_equality_name, requires_named_extra
nab_markersets.markersets   DecisionStore, MarkerSet, factor_membership_marker,
                            intersect_markers, union_markers, variable_names
```

The package root binds no names, so importing `nab_markersets` pulls in no submodules.
