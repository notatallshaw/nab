"""Differential property tests for :mod:`nab_project.lockfile.disjointness`.

`PEP 751`_ requires that all packages to be installed narrow down to
a single entry at install time, so ``validate_marker_disjointness``
must reject any pair of same-name entries whose markers can fire
together.  The validator decides each same-name pair through the
marker algebra: ``m1 and m2 and U`` restricted to a declared
environment, where ``U`` pins undeclared membership names absent and
forbids conflict co-selections.  Each test here re-models the
question as a full filtered-powerset brute force over the declared
install-context universe and requires exact agreement; a divergence
in either direction (validator raises but the model finds no
collision, or vice versa) is a bug.

.. _PEP 751: https://peps.python.org/pep-0751/#packages
"""

from __future__ import annotations

import itertools
import random

import pytest
from hypothesis import given
from hypothesis import strategies as st
from packaging.markers import Marker
from packaging.pylock import Package
from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_project.lockfile.disjointness import (
    DisjointnessError,
    validate_marker_disjointness,
)
from nab_provider.conflict_kind import KIND_EXTRA, KIND_GROUP

from .strategies import BRUTE_FORCE_SETTINGS

PLATFORMS = ("linux", "win32")
PYTHONS = ("3.10", "3.11")

EXTRA_DECLS = ("aa", "b-b", "c-c")
# Unnormalised forms a marker may carry for each declared extra,
# plus one undeclared name; same shape for groups.
EXTRA_NAMES = ("aa", "AA", "b-b", "B.B", "b_b", "c-c", "C_C", "zz")
GROUP_DECLS = ("dev", "test-g")
GROUP_NAMES = ("dev", "DEV", "test-g", "Test_G", "qq")

# The declared pools as plain string lists, for the seeded sampler below.
EXTRA_DECL_POOL: list[str] = list(EXTRA_DECLS)
GROUP_DECL_POOL: list[str] = list(GROUP_DECLS)

env_atoms = st.one_of(
    st.sampled_from([f'sys_platform == "{p}"' for p in PLATFORMS]),
    st.sampled_from([f'python_version == "{v}"' for v in PYTHONS]),
)


def _membership(name: str, negate: bool, variable: str) -> str:
    operator = "not in" if negate else "in"
    return f'"{name}" {operator} {variable}'


extra_atoms = st.builds(
    _membership, st.sampled_from(EXTRA_NAMES), st.booleans(), st.just("extras")
)
group_atoms = st.builds(
    _membership,
    st.sampled_from(GROUP_NAMES),
    st.booleans(),
    st.just("dependency_groups"),
)
atoms = st.one_of(env_atoms, extra_atoms, group_atoms)


@st.composite
def markers(draw: st.DrawFn) -> Marker:
    """Generate a 1-3 atom marker mixing env and membership clauses."""
    n = draw(st.integers(min_value=1, max_value=3))
    parts = [draw(atoms) for _ in range(n)]
    joiners = [draw(st.sampled_from([" and ", " or "])) for _ in range(n - 1)]
    text = parts[0]
    for joiner, part in zip(joiners, parts[1:], strict=True):
        text += joiner + part
    return Marker(text)


@st.composite
def package_entries(draw: st.DrawFn) -> list[Package]:
    """Generate 2-3 same-name entries, each with an optional marker."""
    n = draw(st.integers(min_value=2, max_value=3))
    out = []
    for i in range(n):
        marker = None if draw(st.integers(0, 9)) == 0 else draw(markers())
        out.append(
            Package(
                name=canonicalize_name("pkg"),
                version=Version(f"{i + 1}.0"),
                marker=marker,
            )
        )
    return out


@st.composite
def environment_maps(draw: st.DrawFn) -> dict[str, dict[str, str]]:
    """Generate 1-3 declared environments over the platform/python pools."""
    combos = draw(
        st.lists(
            st.tuples(st.sampled_from(PLATFORMS), st.sampled_from(PYTHONS)),
            min_size=1,
            max_size=3,
            unique=True,
        )
    )
    return {
        f"env{i}": {
            "sys_platform": plat,
            "python_version": py,
            "python_full_version": f"{py}.0",
        }
        for i, (plat, py) in enumerate(combos)
    }


member_items = st.one_of(
    st.tuples(st.just(KIND_EXTRA), st.sampled_from(EXTRA_NAMES)),
    st.tuples(st.just(KIND_GROUP), st.sampled_from(GROUP_NAMES)),
)

exclusive_sets = st.lists(
    st.frozensets(member_items, min_size=2, max_size=3),
    min_size=0,
    max_size=2,
)


def _powerset(items: list[str]) -> list[tuple[str, ...]]:
    """Return every subset of ``items``, including the empty one."""
    return list(
        itertools.chain.from_iterable(
            itertools.combinations(items, r) for r in range(len(items) + 1)
        )
    )


def _model_collides(
    packages: list[Package],
    environments: dict[str, dict[str, str]],
    extras: list[str],
    groups: list[str],
    exclusive: list[frozenset[tuple[str, str]]],
) -> bool:
    """Brute force the full powerset of the declared install-context universe."""
    canon_sets = [
        {(kind, canonicalize_name(name)) for kind, name in s} for s in exclusive
    ]
    seen_envs: list[dict[str, str]] = []
    for env in environments.values():
        if env in seen_envs:
            continue
        seen_envs.append(env)
    for env in seen_envs:
        for extras_subset in _powerset(extras):
            for groups_subset in _powerset(groups):
                active = {(KIND_EXTRA, canonicalize_name(e)) for e in extras_subset} | {
                    (KIND_GROUP, canonicalize_name(g)) for g in groups_subset
                }
                if any(len(s & active) >= 2 for s in canon_sets):
                    continue

                context: dict[str, str | frozenset[str]] = {
                    **env,
                    "extras": frozenset(extras_subset),
                    "dependency_groups": frozenset(groups_subset),
                }
                matching = [
                    package
                    for package in packages
                    if package.marker is None or package.marker.evaluate(context)
                ]
                if len(matching) >= 2:
                    return True
    return False


def _assert_validator_matches_model(
    packages: list[Package],
    environments: dict[str, dict[str, str]],
    extras: list[str],
    groups: list[str],
    exclusive: list[frozenset[tuple[str, str]]],
) -> None:
    """Assert the validator raises iff the full-powerset model collides."""
    expected = _model_collides(packages, environments, extras, groups, exclusive)
    raised = False
    try:
        validate_marker_disjointness(
            packages,
            environments=environments,
            extras=extras,
            groups=groups,
            exclusive_groups=exclusive,
            declared_groups=exclusive,
        )
    except DisjointnessError:
        raised = True
    assert raised == expected, (
        f"validator={'raised' if raised else 'passed'} "
        f"model={'collision' if expected else 'disjoint'}\n"
        f"markers={[str(p.marker) for p in packages]}\n"
        f"envs={environments}\nextras={extras} groups={groups}\n"
        f"exclusive={exclusive}"
    )


@pytest.mark.property
class TestValidatorAgainstPowersetModel:
    """``validate_marker_disjointness`` decides each same-name pair
    with the algebra; the model enumerates the FULL powerset of
    declared extras x groups per environment, filters subsets
    activating two or more members of an exclusive set, and evaluates
    every same-name entry's marker directly.

    The validator must raise exactly when the model finds two entries
    firing for one install context: a missed collision means a broken
    lockfile passes validation, a spurious raise rejects a valid one.
    """

    @given(
        packages=package_entries(),
        environments=environment_maps(),
        extras=st.lists(st.sampled_from(EXTRA_DECLS), unique=True, max_size=3),
        groups=st.lists(st.sampled_from(GROUP_DECLS), unique=True, max_size=2),
        exclusive=exclusive_sets,
    )
    @BRUTE_FORCE_SETTINGS
    def test_validator_agrees_with_brute_force(
        self,
        packages: list[Package],
        environments: dict[str, dict[str, str]],
        extras: list[str],
        groups: list[str],
        exclusive: list[frozenset[tuple[str, str]]],
    ) -> None:
        """Validator raises iff the full-powerset model finds a collision."""
        _assert_validator_matches_model(
            packages, environments, extras, groups, exclusive
        )


def _random_marker(rng: random.Random) -> Marker | None:
    """Build a 1-3 atom marker mixing env and membership clauses, or None."""
    if rng.random() < 0.1:
        return None
    n = rng.randint(1, 3)
    parts = []
    for _ in range(n):
        kind = rng.choice(("env", "extra", "group"))
        if kind == "env":
            variable = rng.choice(("sys_platform", "python_version"))
            pool = PLATFORMS if variable == "sys_platform" else PYTHONS
            parts.append(f'{variable} == "{rng.choice(pool)}"')
        else:
            negate = rng.random() < 0.5
            if kind == "extra":
                parts.append(_membership(rng.choice(EXTRA_NAMES), negate, "extras"))
            else:
                parts.append(
                    _membership(rng.choice(GROUP_NAMES), negate, "dependency_groups")
                )

    text = parts[0]
    for part in parts[1:]:
        text += rng.choice((" and ", " or ")) + part
    return Marker(text)


def _random_packages(rng: random.Random) -> list[Package]:
    """Build 2-4 same-name entries, each with an optional marker."""
    return [
        Package(
            name=canonicalize_name("pkg"),
            version=Version(f"{i + 1}.0"),
            marker=_random_marker(rng),
        )
        for i in range(rng.randint(2, 4))
    ]


def _random_environments(rng: random.Random) -> dict[str, dict[str, str]]:
    """Build 1-3 declared environments over the platform/python pools."""
    combos = rng.sample(
        [(p, v) for p in PLATFORMS for v in PYTHONS],
        rng.randint(1, 3),
    )
    return {
        f"env{i}": {
            "sys_platform": plat,
            "python_version": py,
            "python_full_version": f"{py}.0",
        }
        for i, (plat, py) in enumerate(combos)
    }


def _random_exclusive(
    rng: random.Random, extras: list[str], groups: list[str]
) -> list[frozenset[tuple[str, str]]]:
    """Build 0-2 exclusive sets over members with mixed name forms."""
    pool = [(KIND_EXTRA, n) for n in extras] + [(KIND_GROUP, n) for n in groups]
    exclusive: list[frozenset[tuple[str, str]]] = []
    for _ in range(rng.randint(0, 2)):
        if len(pool) < 2:
            break
        members = rng.sample(pool, rng.randint(2, len(pool)))
        exclusive.append(
            frozenset(
                (kind, name.upper() if rng.random() < 0.5 else name)
                for kind, name in members
            )
        )
    return exclusive


class TestValidatorAgainstRandomLockShapes:
    """A bounded, deterministic differential over random lock shapes.

    The hypothesis property above shrinks toward small counterexamples;
    this seeds a fixed pseudo-random stream and drives a larger corpus of
    whole lock shapes (random same-name entry counts, markers, declared
    extras/groups, and exclusive sets) through the validator and the
    full-powerset oracle in one deterministic pass.
    """

    def test_random_lock_shapes_match_brute_force(self) -> None:
        """Validator and full-powerset model agree on every seeded shape."""
        rng = random.Random(20260717)  # noqa: S311
        for _ in range(1500):
            packages = _random_packages(rng)
            environments = _random_environments(rng)
            extras = rng.sample(EXTRA_DECL_POOL, rng.randint(0, len(EXTRA_DECL_POOL)))
            groups = rng.sample(GROUP_DECL_POOL, rng.randint(0, len(GROUP_DECL_POOL)))
            exclusive = _random_exclusive(rng, extras, groups)
            _assert_validator_matches_model(
                packages, environments, extras, groups, exclusive
            )
