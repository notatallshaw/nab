"""PEP 508 markers represented as sets of environments.

:class:`MarkerSet` normalizes tautologies and contradictions to full and
empty sets and can represent complements PEP 508 cannot spell.
:meth:`~MarkerSet.to_marker_string` serializes representable non-empty
sets and returns ``None`` for full.

Build a set with :meth:`MarkerSet.from_marker`, :meth:`MarkerSet.full` or
:meth:`MarkerSet.empty`; combine with ``&``, ``|``, ``~`` and ``-``; and query
with the decision procedures.
"""

from __future__ import annotations

__lazy_modules__ = (
    "functools",
    "nab_markersets.errors",
    "nab_markersets.python_versions",
    "nab_resolver.diagnostics",
    "packaging.markers",
)

from functools import reduce, wraps
from typing import TYPE_CHECKING, ParamSpec, TypeVar, overload

from packaging.markers import Marker

from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from . import _markersets
from ._compat import override
from ._markersets import variable_names
from .errors import IntractableMarkerSet, UnserializableMarkerSet
from .python_versions import validate_python_environment

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from collections.abc import Set as AbstractSet

    from ._markersets import Formula

# Resource caps, not semantic parameters: no answer depends on their value, so
# neither reaches the public surface. `_MAX_CELLS` bounds one decision and
# `_MAX_WORK` the complete simplification or row equivalence across those decisions.
_MAX_CELLS = 100_000
_MAX_WORK = 100_000_000

__all__ = [
    "DecisionStore",
    "MarkerSet",
    "factor_membership_marker",
    "intersect_markers",
    "union_markers",
    "variable_names",
]

# Promised here rather than where it is written, so help() and a traceback name
# the path the table gives it.
variable_names.__module__ = __name__


def __dir__() -> list[str]:
    return __all__


_MethodParameters = ParamSpec("_MethodParameters")
_MethodResult = TypeVar("_MethodResult")


def _bounded(
    method: Callable[_MethodParameters, _MethodResult],
) -> Callable[_MethodParameters, _MethodResult]:
    """Report a walk's :class:`RecursionError` as the algebra's bounded failure.

    A tree walk recurses as deep as the marker nests, so pathological input
    exhausts the stack where the cell budget would otherwise have caught it.
    """

    @wraps(method)
    def wrapper(
        *args: _MethodParameters.args, **kwargs: _MethodParameters.kwargs
    ) -> _MethodResult:
        try:
            return method(*args, **kwargs)
        except RecursionError as exc:
            msg = "marker nests too deeply to decide"
            raise IntractableMarkerSet(msg) from exc

    return wrapper


class DecisionStore(_markersets.Memo):
    """Scratch several decisions can share, for one piece of work.

    Related sets repartition the same axes, and one store keeps that work.
    Passing none is always correct: answers never depend on it. It grows with
    what it has read, so drop it when the work is done, and do not share one
    across threads.
    """

    __slots__ = ()


def _composition_text(marker: Marker) -> str | None:
    """Return text that can be reparsed without changing literal operands."""
    try:
        text = str(marker)
    except ValueError:
        return None

    return text if "\\" not in text and text.isprintable() else None


def intersect_markers(
    marker: Marker | None, condition: str | Marker, /, *more: str | Marker
) -> Marker:
    """Apply one or more PEP 508 conditions to a marker, preserving their grouping."""
    if not more and isinstance(condition, Marker):
        return condition if marker is None else marker & condition

    conditions = (condition, *more)
    initial = _composition_text(marker) if marker is not None else ""
    if initial is not None:
        parts = []
        for operand in conditions:
            text = (
                _composition_text(operand) if isinstance(operand, Marker) else operand
            )
            if text is None:
                break

            parts.append(text)
        else:
            parts.sort()
            if marker is not None:
                parts.insert(0, initial)
            return Marker(" and ".join(f"({part})" for part in parts))

    # Combine parsed operands directly when rendering would change a literal.
    operands = (
        operand if isinstance(operand, Marker) else Marker(operand)
        for operand in conditions
    )
    return (
        reduce(Marker.__and__, operands)
        if marker is None
        else reduce(Marker.__and__, operands, marker)
    )


@overload
def union_markers(markers: Iterable[Marker]) -> Marker: ...


@overload
def union_markers(markers: Iterable[Marker | None]) -> Marker | None: ...


def union_markers(markers: Iterable[Marker | None]) -> Marker | None:
    """Join PEP 508 conditions without deciding which environments satisfy them.

    An unconditional alternative makes the result unconditional. An empty
    collection has no marker to emit.
    """
    by_text: dict[str, Marker] = {}
    parsed_only: list[Marker] = []
    for marker in markers:
        if marker is None:
            return None

        text = _composition_text(marker)
        if text is None:
            parsed_only.append(marker)
        else:
            by_text.setdefault(text, marker)

    if not by_text:
        if parsed_only:
            return reduce(Marker.__or__, parsed_only)

        msg = "union_markers requires at least one marker"
        raise ValueError(msg)

    # Parse once. Folding binary unions would copy an ever-growing marker list.
    joined = (
        next(iter(by_text.values()))
        if len(by_text) == 1
        else Marker(" or ".join(f"({text})" for text in sorted(by_text)))
    )
    return reduce(Marker.__or__, parsed_only, joined) if parsed_only else joined


def factor_membership_marker(marker: str | Marker) -> str:
    """Return equivalent text with certified membership factoring.

    Other shapes and bounded refusals keep the original text.
    """
    text = str(marker)
    try:
        return _markersets.factor_membership_marker(text, _MAX_WORK)
    except (
        IntractableMarkerSet,
        UnserializableMarkerSet,
        RecursionError,
        UnicodeEncodeError,
    ):
        return text


class MarkerSet:
    """A set of environments: the denotation of a PEP 508 marker. Immutable.

    A caller builds one only through the factories (:meth:`from_marker`,
    :meth:`full`, :meth:`empty`); calling ``MarkerSet(...)`` raises
    :class:`TypeError`.

    The algebra is closed under :meth:`intersection`, :meth:`union`,
    :meth:`complement` and :meth:`difference`, which always return a
    ``MarkerSet``. :meth:`simplify` and :meth:`to_marker_string` are the two that
    can refuse, both at the marker-grammar boundary. ``==`` is structural;
    :meth:`equivalent` is semantic.

    Python values have at most three release components, no nonzero epoch
    or post release. ``python_full_version`` permits prerelease, development
    and local suffixes; ``python_version`` is its unqualified major.minor.
    Comparison literals still follow PEP 440.

    The procedures partition each named axis into cells. Every atom is
    constant within a cell, and the set is read once per cell. The
    substring construction below is the one over-approximation.

    A substring test on a version-dispatch variable (``python_version``,
    ``python_full_version``, ``platform_release``, ``implementation_version``)
    is decided as its own free boolean, independent of the variable's value,
    because the versions that embed a literal are not enumerable from the
    literal. On a string variable the two readings share one axis, and there
    the contradiction is decided:

    >>> opaque = 'python_version == "3.9" and "9" not in python_version'
    >>> MarkerSet.from_marker(opaque).is_empty()
    False
    >>> decided = 'os_name == "posix" and "posix" not in os_name'
    >>> MarkerSet.from_marker(decided).is_empty()
    True

    So ``True`` from :meth:`is_empty` is safe and ``False`` is the weak answer.
    :meth:`witness` and :meth:`evaluate` do not inherit it.
    """

    __slots__ = ("_tree",)

    #: The normalised op-tree this set denotes.
    _tree: Formula

    # NoReturn is the truthful annotation and mypy then reads every class-level
    # access as Never.
    def __new__(cls, *_args: object, **_kwargs: object) -> MarkerSet:  # noqa: PYI034
        """Refuse direct construction, naming the three factories instead."""
        msg = DiagnosticMessage(
            "cannot create 'MarkerSet' instances directly",
            suggestions=(
                Suggestion(
                    "use MarkerSet.from_marker(), MarkerSet.full(), or "
                    "MarkerSet.empty()"
                ),
            ),
        )
        raise TypeError(msg)

    @classmethod
    def _wrap(cls, tree: Formula) -> MarkerSet:
        """Return a set wrapping ``tree``, bypassing the :meth:`__new__` refusal."""
        self = object.__new__(cls)
        self._tree = tree
        return self

    # ---- construction

    @classmethod
    @_bounded
    def from_marker(cls, marker: str | Marker) -> MarkerSet:
        """Return the set of environments a marker denotes.

        A ``Marker`` is read through ``str()``. A
        blank string is the absent marker and gives the full set, where
        packaging refuses it.

        :raises ValueError: packaging's ``InvalidMarker`` if ``marker`` is a
            string the grammar rejects, and its ``UndefinedComparison`` if an
            operator has no meaning on the variable and literal it compares.
        :raises IntractableMarkerSet: if the marker nests past the stack, or a
            ``~=`` literal overruns the interpreter's integer-string limit.
            Under the other operators that surfaces on the first decision.
        """
        return cls._wrap(_markersets.parse(marker))

    @classmethod
    @_bounded
    def from_marker_with_variables(
        cls, marker: str | Marker
    ) -> tuple[MarkerSet, frozenset[str]]:
        """Return a marker set and the variable names from the same parsed syntax.

        Names include variables removed by normalization, as in ``variable_names``.
        Marker objects are rendered once. Conversion failures match ``from_marker``.
        """
        tree, names = _markersets.parse_with_variables(marker)
        return cls._wrap(tree), names

    @classmethod
    def full(cls) -> MarkerSet:
        """Return the full set: every environment (an absent, always-true marker)."""
        return cls._wrap(_markersets.TRUE)

    @classmethod
    def empty(cls) -> MarkerSet:
        """Return the empty set: no environment (a contradiction)."""
        return cls._wrap(_markersets.FALSE)

    # ---- algebra

    def intersection(self, other: MarkerSet) -> MarkerSet:
        """Return the set of environments in both this set and ``other``."""
        return self._wrap(_markersets.make_and((self._tree, other._tree)))

    def union(self, other: MarkerSet) -> MarkerSet:
        """Return the set of environments in either this set or ``other``."""
        return self._wrap(_markersets.make_or((self._tree, other._tree)))

    def complement(self) -> MarkerSet:
        """Return the set of environments this set excludes."""
        return self._wrap(_markersets.make_not(self._tree))

    def difference(self, other: MarkerSet) -> MarkerSet:
        """Return the set of environments in this set and not in ``other``."""
        return self._wrap(
            _markersets.make_and((self._tree, _markersets.make_not(other._tree)))
        )

    def __and__(self, other: object) -> MarkerSet:
        """Operator alias for :meth:`intersection`."""
        if not isinstance(other, MarkerSet):
            return NotImplemented
        return self.intersection(other)

    def __or__(self, other: object) -> MarkerSet:
        """Operator alias for :meth:`union`."""
        if not isinstance(other, MarkerSet):
            return NotImplemented
        return self.union(other)

    def __invert__(self) -> MarkerSet:
        """Operator alias for :meth:`complement`."""
        return self.complement()

    def __sub__(self, other: object) -> MarkerSet:
        """Operator alias for :meth:`difference`."""
        if not isinstance(other, MarkerSet):
            return NotImplemented
        return self.difference(other)

    # ---- identity

    @override
    def __eq__(self, other: object) -> bool:
        """Whether ``other`` was built from the same tree over the same atoms.

        Structural, so a set parsed twice from one marker compares equal:

        >>> MarkerSet.from_marker('sys_platform == "linux"') == MarkerSet.from_marker(
        ...     'sys_platform == "linux"'
        ... )
        True

        Equal sets can have unequal trees: ``a & b`` differs
        from ``b & a``, and ``a | ~a`` from :meth:`full`. Use
        :meth:`equivalent` for semantics.
        """
        if not isinstance(other, MarkerSet):
            return NotImplemented
        return self._tree.key() == other._tree.key()

    @override
    def __hash__(self) -> int:
        """Hash the key :meth:`__eq__` compares, so equal sets hash alike.

        Deliberately not :func:`_bounded`: ``dict`` and ``set`` call this where
        the caller wrote no marker code, so a tree nested past the stack should
        surface as CPython's own :class:`RecursionError` rather than as the
        algebra's failure.
        """
        return hash(self._tree.key())

    # ---- decision procedures

    @_bounded
    def is_empty(self, *, store: DecisionStore | None = None) -> bool:
        """Whether no environment satisfies this set (the marker is a contradiction).

        Not exact: :class:`MarkerSet` names the construction it misreads and
        which way it errs. Every other decision procedure reduces to this one,
        so all of them inherit that gap.

        :raises IntractableMarkerSet: if deciding the set exceeds the internal
            cell budget, or the marker nests past the stack.
        """
        return _markersets.is_empty(self._tree, _MAX_CELLS, store)

    @_bounded
    def is_full(self, *, store: DecisionStore | None = None) -> bool:
        """Whether every environment satisfies this set (the marker is a tautology).

        ``(~self).is_empty()``.

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        return _markersets.is_empty(_markersets.make_not(self._tree), _MAX_CELLS, store)

    @_bounded
    def is_disjoint(
        self, other: MarkerSet, *, store: DecisionStore | None = None
    ) -> bool:
        """Whether this set and ``other`` share no environment.

        ``(self & other).is_empty()``.

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        return _markersets.is_empty(
            _markersets.make_and((self._tree, other._tree)), _MAX_CELLS, store
        )

    @_bounded
    def is_subset(
        self, other: MarkerSet, *, store: DecisionStore | None = None
    ) -> bool:
        """Whether every environment in this set is in ``other``.

        ``(self & ~other).is_empty()``, the set reading of ``self`` implies
        ``other``.

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        return _markersets.is_empty(
            _markersets.make_and((self._tree, _markersets.make_not(other._tree))),
            _MAX_CELLS,
            store,
        )

    def is_superset(
        self, other: MarkerSet, *, store: DecisionStore | None = None
    ) -> bool:
        """Whether every environment in ``other`` is in this set.

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        return other.is_subset(self, store=store)

    @_bounded
    def equivalent(
        self, other: MarkerSet, *, store: DecisionStore | None = None
    ) -> bool:
        """Whether the two sets denote the same environments.

        Containment both ways, which ``==`` cannot cheaply provide. The two
        decisions read the same two trees, so they share a store whether or not
        one is passed.

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        if store is None:
            store = DecisionStore()
        return _markersets.is_empty(
            _markersets.make_and((self._tree, _markersets.make_not(other._tree))),
            _MAX_CELLS,
            store,
        ) and _markersets.is_empty(
            _markersets.make_and((other._tree, _markersets.make_not(self._tree))),
            _MAX_CELLS,
            store,
        )

    @_bounded
    def equivalent_within(
        self, other: MarkerSet, within: MarkerSet, *, store: DecisionStore | None = None
    ) -> bool:
        """Whether the two sets denote the same environments inside ``within``.

        Deciding each row of ``within`` under its own pins keeps a wide
        multi-platform universe decidable, where complementing the whole matrix
        at once does not. Use :meth:`equivalent` when the universe is full. An
        empty ``within`` makes every pair equivalent; :meth:`simplify` refuses
        it instead. Preparation and comparisons share a bounded work budget.

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        return _markersets.equivalent_within_rows(
            self._tree, other._tree, within._tree, _MAX_CELLS, store, max_work=_MAX_WORK
        )

    # ---- restriction

    @_bounded
    def restrict(self, env: Mapping[str, str | AbstractSet[str]]) -> MarkerSet:
        """Substitute the variables ``env`` provides, leaving the rest.

        A variable ``env`` omits stays in the result, where :meth:`evaluate`
        would raise.

        >>> both = MarkerSet.from_marker(
        ...     'sys_platform == "linux" and python_version >= "3.11"'
        ... )
        >>> both.restrict({"sys_platform": "linux"}).to_marker_string()
        'python_version >= "3.11"'

        :raises ValueError: if a supplied Python value is unsupported.
        :raises IntractableMarkerSet: if a version literal or value overruns the
            integer-string limit, or the marker nests past the stack.
        """
        prepared = _markersets.prepare_environment(env)
        _markersets.reject_oversized_literals(self._tree, prepared)
        validate_python_environment(prepared)
        return self._wrap(_markersets.restrict_tree(self._tree, prepared))

    @_bounded
    def with_cpython_implementation_version(self) -> MarkerSet:
        """Read ``implementation_version`` from ``python_full_version`` on CPython.

        The caller supplies the interpreter choice. Other marker variables keep
        their original meaning.
        """
        return self._wrap(_markersets.with_cpython_implementation_version(self._tree))

    @_bounded
    def set_memberships(self) -> frozenset[tuple[str, str]]:
        """Return the ``(variable, canonical name)`` pairs on set-valued variables.

        Only ``extra``, ``extras`` and ``dependency_groups`` hold sets, so a
        substring test on a string variable is not one of these.

        >>> sorted(MarkerSet.from_marker('extra == "GPU"').set_memberships())
        [('extra', 'gpu')]
        """
        return _markersets.membership_literals_of(self._tree)

    # ---- evaluation and witness

    @_bounded
    def evaluate(self, env: Mapping[str, str | AbstractSet[str]]) -> bool:
        """Whether a full environment is in the set (set variables take sets).

        Exact: no cell decomposition runs, so the gap :meth:`is_empty` carries
        does not apply.

        >>> MarkerSet.from_marker('extra == "gpu"').evaluate(
        ...     {"extra": frozenset({"cpu", "gpu"})}
        ... )
        True

        :raises KeyError: packaging's ``UndefinedEnvironmentName``, if the
            marker references a variable ``env`` does not supply.
        :raises ValueError: if a supplied Python value is unsupported.
        :raises IntractableMarkerSet: if a version literal or value overruns the
            integer-string limit, or the marker nests past the stack.
        """
        prepared = _markersets.prepare_environment(env)
        _markersets.reject_oversized_literals(self._tree, prepared)
        validate_python_environment(prepared)
        return _markersets.evaluate_tree(self._tree, prepared)

    def __contains__(self, env: Mapping[str, str | AbstractSet[str]]) -> bool:
        """Operator alias for :meth:`evaluate`, so ``env in marker_set`` reads."""
        return self.evaluate(env)

    @_bounded
    def witness(
        self, *, store: DecisionStore | None = None
    ) -> dict[str, str | frozenset[str]] | None:
        """Return an environment in this set, or ``None`` when none is found.

        Never wrong: the environment is checked against the set before it is
        returned, so it does not inherit the gap :meth:`is_empty` carries. ``None``
        is weaker than empty, because the search reads the same partition.

        >>> minor = MarkerSet.from_marker('python_version >= "3.11"')
        >>> exact = MarkerSet.from_marker('python_full_version >= "3.11.0"')
        >>> (minor & ~exact).witness()["python_full_version"]
        '3.11.0.dev0'

        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        return _markersets.witness(self._tree, _MAX_CELLS, store)

    # ---- simplification

    @_bounded
    def simplify(
        self, *, within: MarkerSet, store: DecisionStore | None = None
    ) -> MarkerSet:
        """Return a set that agrees with this one on every point of ``within``.

        Pass the union of a lock's declared environments as ``within`` for a
        universe-aware result, or :meth:`full` for a context-free factoring.
        The result need not be the smallest equivalent set.
        It may differ outside ``within``.

        >>> wide = MarkerSet.from_marker(
        ...     'python_version == "3.10" or python_version == "3.11"'
        ...     ' or python_version >= "3.10" and platform_system != "Linux"'
        ... )
        >>> supported = MarkerSet.from_marker(
        ...     'python_version >= "3.9" and python_version < "3.12"'
        ... )
        >>> wide.simplify(within=supported).to_marker_string()
        'python_version >= "3.10"'

        :raises ValueError: if ``within`` is the empty set, which makes every set
            vacuously equivalent.
        :raises UnserializableMarkerSet: if the set holds the complement of a
            version comparison, which has no negation in the grammar.
        :raises IntractableMarkerSet: if a decision exceeds the internal
            cell budget, if simplification exceeds the internal work budget,
            or if the marker nests past the stack.
        """
        if _markersets.universe_is_empty(within._tree, _MAX_CELLS, store):
            msg = "within must not be the empty set"
            raise ValueError(msg)
        return self._wrap(
            _markersets.simplify_within(
                self._tree, within._tree, _MAX_CELLS, _MAX_WORK, store
            )
        )

    # ---- serialisation

    @_bounded
    def to_marker_string(self, *, store: DecisionStore | None = None) -> str | None:
        """Return a marker string denoting this set, or ``None`` for the full set.

        ``None`` means no marker is needed. A set the grammar cannot spell
        raises rather than emit a string for some other set, and what is
        returned is parsed back and checked equivalent first.

        >>> MarkerSet.from_marker('os_name == "posix"').to_marker_string()
        'os_name == "posix"'
        >>> MarkerSet.full().to_marker_string() is None
        True

        :raises UnserializableMarkerSet: for the empty set, and for a complement
            no marker operator spells.
        :raises IntractableMarkerSet: see :meth:`is_empty`.
        """
        if store is None:
            store = DecisionStore()
        if self.is_full(store=store):
            return None
        if self.is_empty(store=store):
            msg = "the empty set has no marker string"
            raise UnserializableMarkerSet(msg)

        text = _markersets.serialize(_markersets.to_nnf(self._tree))
        rebuilt = MarkerSet.from_marker(text)
        if not self.equivalent(rebuilt, store=store):
            msg = "serialisation is not round-trip sound"
            raise UnserializableMarkerSet(msg)
        return text

    @override
    def __repr__(self) -> str:
        """Return a short summary of the set."""
        return f"<{type(self).__name__} {_markersets.describe(self._tree)!r}>"
