"""Corpus differential harness for MarkerSet.simplify.

``simplify_corpus.json`` holds 34 per-package markers, each with its lock's declared
``environments`` rows, from eight PEP 751 locks nab wrote while surveying marker
sizes across real projects.

The brute-force oracle below is a second, independent minimiser, used to
cross-check soundness and minimality. It finds the smallest variable subset that
reproduces a marker's environment selection over a finite universe, then
factors. Dropping whole variables is weaker than dropping don't-care atoms per
clause, so it bounds the minimal size from above rather than reaching it.
"""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from packaging.markers import Marker

from nab_markersets.marker_syntax import marker_terms

if TYPE_CHECKING:
    from packaging._parser import MarkerItem, MarkerList


class _MarkerCase(TypedDict):
    marker: str
    environments: list[str]


class _CorpusEntry(_MarkerCase):
    lock: str
    package: str


# The tiers the oracle reaches on FIXTURES, in marker-string characters.
TOTAL_CHARS = 9742
CONTEXT_AWARE_CHARS = 1188
CONTEXT_AWARE_PCT = 87.8
CONTEXT_FREE_CHARS = 7332
CONTEXT_FREE_PCT = 24.7

# What the algebra operator reaches on the same corpus, dropping don't-care
# atoms per clause where the oracle can only drop whole variables.
OPERATOR_CONTEXT_AWARE_CHARS = 1010
OPERATOR_CONTEXT_FREE_CHARS = 5866

MARKER_VARS_ORDER = [
    "python_version",
    "sys_platform",
    "platform_machine",
    "platform_python_implementation",
    "implementation_name",
    "platform_system",
    "os_name",
]

STRING_SENTINEL = "__other__"
VERSION_SENTINEL = "3.99"


def env_dict_from_marker(marker_str: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for var, op, val in _iter_atoms(marker_terms(Marker(marker_str))):
        if str(op) == "==":
            env[str(var)] = str(val)

    pv = env.get("python_version")
    if pv and "python_full_version" not in env:
        env["python_full_version"] = pv + ".0"
    sysp = env.get("sys_platform")
    if sysp:
        env.setdefault("os_name", {"win32": "nt"}.get(sysp, "posix"))
        env.setdefault(
            "platform_system",
            {"linux": "Linux", "darwin": "Darwin", "win32": "Windows"}.get(sysp, sysp),
        )
    env.setdefault("platform_python_implementation", "CPython")
    env.setdefault("implementation_name", "cpython")
    env.setdefault("extra", "")
    return env


def selects(marker_str: str | None, universe: list[dict[str, str]]) -> frozenset[int]:
    if marker_str is None:
        return frozenset(range(len(universe)))
    m = Marker(marker_str)
    return frozenset(i for i, env in enumerate(universe) if m.evaluate(env))


def _clause_to_str(clause: frozenset[str]) -> str:
    return " and ".join(sorted(clause))


def _render_factored(clauses: set[frozenset[str]]) -> str:
    common = frozenset.intersection(*clauses)
    lead = _clause_to_str(common)
    if common in clauses:
        return lead

    residual = sorted((clause - common for clause in clauses), key=sorted)
    inner = " or ".join(
        _clause_to_str(part) if len(part) == 1 else f"({_clause_to_str(part)})"
        for part in residual
    )
    return f"{lead} and ({inner})" if lead else inner


def achievable_min_marker(
    selected: frozenset[int],
    universe: list[dict[str, str]],
    marker_vars: list[str],
) -> str:
    """Find the first smallest set of axes separating the two groups of rows."""
    if not selected or len(selected) == len(universe):
        return ""

    for size in range(1, len(marker_vars) + 1):
        for keys in itertools.combinations(marker_vars, size):
            points = [tuple(row[key] for key in keys) for row in universe]
            included = {points[index] for index in selected}
            if any(
                point in included
                for index, point in enumerate(points)
                if index not in selected
            ):
                continue

            return _render_factored(
                {
                    frozenset(
                        f'{key} == "{value}"'
                        for key, value in zip(keys, point, strict=True)
                    )
                    for point in included
                }
            )

    msg = "The observed marker variables cannot distinguish the selected rows"
    raise AssertionError(msg)


def build_grid_universe(
    marker_vars: list[str], observed: dict[str, set[str]]
) -> list[dict[str, str]]:
    axes = []
    for v in marker_vars:
        vals = sorted(observed.get(v, set()))
        sentinel = VERSION_SENTINEL if "version" in v else STRING_SENTINEL
        if sentinel not in vals:
            vals = [*vals, sentinel]
        axes.append([(v, val) for val in vals])
    grid = []
    for combo in itertools.product(*axes):
        env = dict(combo)
        pv = env.get("python_version")
        if pv and "python_full_version" not in env:
            env["python_full_version"] = pv + ".0"
        env.setdefault("extra", "")
        grid.append(env)
    return grid


def marker_vars_of(marker_strings: list[str]) -> list[str]:
    used: set[str] = set()
    for mk in marker_strings:
        for node in _iter_atoms(marker_terms(Marker(mk))):
            used.add(str(node[0]))
    return [v for v in MARKER_VARS_ORDER if v in used] or list(used)


def observed_values(
    marker_strings: list[str],
    universe: list[dict[str, str]],
    marker_vars: list[str],
) -> dict[str, set[str]]:
    observed: dict[str, set[str]] = {v: set() for v in marker_vars}
    for env in universe:
        for v in marker_vars:
            if v in env:
                observed[v].add(env[v])
    for mk in marker_strings:
        for node in _iter_atoms(marker_terms(Marker(mk))):
            var, op, val = node
            if str(op) == "==" and str(var) in observed:
                observed[str(var)].add(str(val))
    return observed


def _iter_atoms(markers: MarkerList) -> Iterator[MarkerItem]:
    for node in markers:
        if isinstance(node, list):
            yield from _iter_atoms(node)
        elif isinstance(node, tuple):
            yield node


# Fifteen minors make the whole-matrix complement of a single-platform full span
# overrun the cell budget while the row-restricted oracle stays cheap.
WIDE_PYS = [f"3.{i}" for i in range(15)]
NARROW_PYS = [f"3.{i}" for i in range(9, 15)]
WIDE_PLATS = [
    ("linux", "x86_64"),
    ("linux", "aarch64"),
    ("darwin", "arm64"),
    ("darwin", "x86_64"),
    ("win32", "AMD64"),
]


def _rows(pys: list[str]) -> list[str]:
    return [
        f'python_version == "{py}" and sys_platform == "{sp}" '
        f'and platform_machine == "{mach}"'
        for py in pys
        for sp, mach in WIDE_PLATS
    ]


def wide_universe() -> list[str]:
    """The declared rows: every python minor crossed with every platform."""
    return _rows(WIDE_PYS)


def narrow_universe() -> list[str]:
    """A smaller declared universe for the structural (non-overrun) checks."""
    return _rows(NARROW_PYS)


def _full_span(sp: str, mach: str, pys: list[str]) -> str:
    return " or ".join(
        f'(python_version == "{py}" and sys_platform == "{sp}" '
        f'and platform_machine == "{mach}")'
        for py in pys
    )


def wide_curated() -> list[_MarkerCase]:
    """Single-platform full-span markers whose whole-matrix oracle overruns.

    Each pairs a marker with the declared multi-platform universe; the
    row-restricted oracle collapses each to its platform pin.
    """
    universe = wide_universe()
    return [
        {"marker": _full_span("linux", "x86_64", WIDE_PYS), "environments": universe},
        {"marker": _full_span("darwin", "arm64", WIDE_PYS), "environments": universe},
    ]


FIXTURES: list[_CorpusEntry] = json.loads(
    Path(__file__).with_name("simplify_corpus.json").read_text(encoding="utf-8")
)
