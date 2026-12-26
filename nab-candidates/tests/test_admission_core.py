"""Preference proofs accept a non-Python version catalogue through the public API."""

from __future__ import annotations

from collections.abc import Mapping

import pytest

from nab_candidates._compat import override
from nab_candidates.admission import (
    AdmissionScope,
    AdmissionStatus,
    IncompleteAdmissionError,
    YankAdmissionSearch,
    _KnownFacts,
)
from nab_candidates.file_search import (
    CatalogueAdmission,
    FileMetadataKey,
    FileSearchKey,
    FileSearchProvider,
    YankAdmissionKey,
)
from nab_candidates.resolution import CandidateResolution
from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
)
from nab_resolver.proofs import select_dependency_causes
from nab_resolver.ranges import Range
from nab_resolver.resolver import Resolver, ResolverProvider
from nab_resolver.root import ROOT
from nab_resolver.types import (
    Incompatibility,
    IncompatibilityCause,
    RootRequirement,
    Term,
)

from .catalogue_fixtures import Catalogue, Choice, Data, Pin


class Search(YankAdmissionSearch[Choice, Range[int], Pin]):
    """Check yank admission using an integer-version catalogue."""

    def __init__(
        self,
        catalogue: Catalogue,
        *,
        refresh: bool = False,
        max_steps: int = 100_000,
    ) -> None:
        super().__init__(
            {"dep": Range[int].full()},
            [Pin("dep", 1)],
            {},
            refresh_incomplete=refresh,
            max_steps=max_steps,
        )
        self._catalogue = catalogue

    @property
    @override
    def catalogue(self) -> Catalogue:
        return self._catalogue


def test_proxy_projects_original_dependency_choices_and_skips_permission_facts() -> (
    None
):
    parent = Choice("parent", 10)
    sibling = Choice("parent", 11)
    child = Choice("child", 2)
    catalogue = Catalogue((parent, sibling, child))
    catalogue.facts[parent] = Data({"child": Range.singleton(2)})
    proxy = FileSearchProvider(CatalogueAdmission(catalogue, {}, (), {}))
    parent_token = proxy.identify(parent)
    child_token = proxy.identify(child)
    proxy.identify(sibling)
    dependency = Incompatibility[FileSearchKey, int](
        [
            Term(FileMetadataKey(parent_token), Range.singleton(0), positive=True),
            Term("child", Range.singleton(child_token), positive=False),
        ],
        cause=IncompatibilityCause.DEPENDENCY,
    )

    projected = proxy.project_requirements(dependency)

    assert len(projected) == 1
    assert [term.package for term in projected[0].terms] == ["parent", "child"]
    parent_range = projected[0].terms[0].constraint
    assert parent_range == Range.singleton(parent_token)
    assert projected[0].terms[1].constraint == Range.singleton(child_token)
    assert not projected[0].terms[1].is_positive()
    assert list(proxy.matching_candidates("parent", parent_range)) == [parent]
    assert list(
        proxy.matching_candidates(
            "parent", Range.from_versions((parent_token, child_token))
        )
    ) == [parent]

    permission = Incompatibility[FileSearchKey, int](
        [Term(YankAdmissionKey(parent_token), Range.full(), positive=True)],
        cause=IncompatibilityCause.DEPENDENCY,
    )
    absent = Incompatibility[FileSearchKey, int](
        [Term("child", Range.full(), positive=True)],
        cause=IncompatibilityCause.NO_VERSIONS,
    )

    assert proxy.project_requirements(permission) == []
    assert proxy.project_requirements(absent) == []

    assert list(proxy.empty_requirements(absent)) == []
    assert list(proxy.empty_requirements(dependency)) == []
    dependency.terms[1] = Term("child", Range.empty(), positive=False)
    assert list(proxy.empty_requirements(dependency)) == [("child", Range.singleton(2))]


@pytest.mark.parametrize(
    "cause", [IncompatibilityCause.ROOT, IncompatibilityCause.DEPENDENCY]
)
def test_an_empty_clause_contributes_no_requirements(
    cause: IncompatibilityCause,
) -> None:
    proxy = FileSearchProvider(CatalogueAdmission(Catalogue(()), {}, (), {}))
    clause = Incompatibility[FileSearchKey, int]([], cause=cause)

    assert proxy.project_requirements(clause) == []
    assert list(proxy.empty_requirements(clause)) == []


def test_proxy_failure_preserves_empty_original_root_constraints() -> None:
    proxy = FileSearchProvider(
        CatalogueAdmission(
            Catalogue(()),
            {"child": Range.singleton(2)},
            (),
            {"child": Range.singleton(1)},
        )
    )
    with pytest.raises(ResolutionError) as caught:
        proxy.select()

    proof = caught.value.incompatibility
    assert proof is not None
    requests = [
        request for node in proof.walk() for request in proxy.empty_requirements(node)
    ]
    assert requests == [("child", Range.empty())]

    projected = proxy.project_requirements(proof)

    assert len(projected) == 1
    assert projected[0].terms[0].package is ROOT
    assert projected[0].terms[1].package == "child"
    assert projected[0].terms[1].constraint.is_empty


def test_proxy_failure_does_not_treat_an_extras_base_as_a_root() -> None:
    base = Choice("dep", 1)
    extra = Choice("dep[x]", 1)
    proxy = FileSearchProvider(
        CatalogueAdmission(
            Catalogue((base, extra)),
            {"dep[x]": Range[int].full()},
            (),
            {"dep": Range.singleton(2)},
        )
    )

    with pytest.raises(ResolutionError) as caught:
        proxy.select()

    proof = caught.value.incompatibility
    assert proof is not None
    assert [
        request for node in proof.walk() for request in proxy.empty_requirements(node)
    ] == []


def test_complete_live_failure_preserves_proof_with_a_limited_budget() -> None:
    files = tuple(Choice("dep", version) for version in range(16))
    catalogue = Catalogue(files)
    declaration = Data({"absent": Range.singleton(1)}, (Pin("absent", 1),))
    catalogue.metadata.update(dict.fromkeys(files, declaration))
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"dep": Range[int].full()},
        (),
        {},
        extend_exact_listings=False,
        refresh_incomplete=True,
        max_rounds=180,
        try_live=True,
    )

    with pytest.raises(ResolutionError) as caught:
        session.solve()

    assert caught.value.incompatibility is not None
    assert session.remaining_rounds > 0


def test_live_failure_keeps_the_hosts_completion_check() -> None:
    provider = FileSearchProvider(
        CatalogueAdmission(Catalogue(()), {"absent": Range[int].full()}, (), {}),
        query_is_complete=lambda _scope: False,
    )
    session = CandidateResolution(provider, try_live=True)

    with pytest.raises(IncompleteAdmissionError):
        session.solve()


def test_live_failure_keeps_a_prepared_candidate_with_unencoded_dependencies() -> None:
    parent = Choice("parent", 1)
    catalogue = Catalogue((parent,))
    catalogue.prepare(parent)
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"absent": Range[int].full(), "parent": Range[int].full()},
        (),
        {},
        extend_exact_listings=False,
        try_live=True,
    )

    assert session.try_live_candidates() is None


@pytest.mark.parametrize("repeat", [False, True])
def test_live_failure_rechecks_a_listing_filtered_by_catalogue_policy(
    repeat: bool,
) -> None:
    parent = Choice("parent", 1)
    older, newer = Choice("dep", 1), Choice("dep", 2)

    class ChangingOrder(Catalogue):
        @override
        def ordered(self, package: str, allowed: Range[int]) -> list[Choice]:
            choices = super().ordered(package, allowed)
            if package == "dep" and parent not in self.facts:
                return [older, older] if repeat else [older]

            return choices

    catalogue = ChangingOrder((parent, older, newer))
    catalogue.metadata[older] = None
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full(), "dep": Range[int].full()},
        (),
        {},
        extend_exact_listings=False,
        refresh_incomplete=True,
        try_live=True,
    )

    assert session.solve().candidates == {"parent": parent, "dep": newer}


def test_parameterized_scope_has_immutable_hash_keys() -> None:
    candidate = Choice("dep", 1)
    scope = AdmissionScope[Choice](frozenset({candidate}), frozenset({"dep"}), "dep")
    cached = {scope: "proved"}

    assert (
        cached[AdmissionScope(frozenset({candidate}), frozenset({"dep"}), "dep")]
        == "proved"
    )
    assert AdmissionScope[Choice]() not in cached
    assert scope != AdmissionScope(frozenset({candidate}), frozenset({"dep"}), "other")
    assert scope != object()

    for attribute in ("fixed", "live", "target"):
        with pytest.raises(AttributeError):
            setattr(scope, attribute, None)


@pytest.mark.parametrize("live_solution", [False, True])
def test_nested_search_leaves_proof_requests_with_their_owner(
    *, live_solution: bool
) -> None:
    live = Choice("dep", 1)
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((live, yanked))
    catalogue.facts[yanked] = Data({})
    outer = Search(catalogue)
    inner = Search(Catalogue(()))
    selected = {"dep": yanked}

    def attempt(scope: AdmissionScope[Choice]) -> dict[str, Choice]:
        def inside(inner_scope: AdmissionScope[Choice]) -> dict[str, Choice]:
            assert inner_scope == AdmissionScope()
            if scope.target:
                if live_solution:
                    return {"dep": live}

                raise ResolutionError("no live solution")

            assert outer.check(yanked, selected, scope) is AdmissionStatus.ALLOWED
            return selected

        return inner.run(inside)

    assert outer.run(attempt) == ({"dep": live} if live_solution else selected)


@pytest.mark.parametrize(
    "metadata",
    [
        pytest.param(Data({"missing": Range.singleton(1)}), id="missing-dependency"),
        pytest.param(None, id="refused-metadata"),
    ],
)
def test_known_facts_refute_a_yanked_selection(metadata: Data | None) -> None:
    live = Choice("dep", 1)
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((live, yanked))
    catalogue.facts[yanked] = metadata
    search = Search(catalogue)
    selected = {"dep": yanked}
    statuses: list[AdmissionStatus] = []

    def attempt(scope: AdmissionScope[Choice]) -> dict[str, Choice]:
        if scope.target:
            raise ResolutionError("the live metadata rejected its candidate")

        statuses.append(search.check(yanked, selected, scope))
        return selected

    assert search.run(attempt) == selected
    assert statuses == [AdmissionStatus.IMPOSSIBLE]
    if metadata is not None:
        assert search.stats.rounds > 0


def test_known_facts_preserve_restrictions_rejections_and_extra_identity() -> None:
    one = Choice("dep", 1)
    two = Choice("dep", 2)
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((one, two, yanked))
    catalogue.facts[two] = None
    context = (AdmissionScope(live=frozenset({"dep"})), frozenset())
    facts = _KnownFacts(catalogue, {"dep": Range.singleton(1)}, context)

    allowed = facts.encode("dep", Range[int].full())
    assert facts.choose_version("dep", allowed) == facts.identify(one)
    assert facts.has_satisfying_version("dep", allowed)
    assert not facts.has_satisfying_version("dep", Range[int].empty())
    assert facts.identify(yanked) not in allowed
    assert facts.prioritize("dep", allowed, {}) == len(catalogue.items)

    extra = Choice("dep[feature]", 1)
    dependencies = facts.get_dependencies(extra.package, facts.identify(extra))
    assert {token for token in facts.items if token in dependencies["dep"]} == {
        facts.identify(one)
    }
    assert one not in catalogue.facts


@pytest.mark.parametrize("live_only", [False, True])
def test_known_fact_encoding_preserves_sparse_ids(live_only: bool) -> None:
    one, two, three = (Choice("dep", version) for version in (1, 2, 3))
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((one, two, three, yanked))
    catalogue.facts[two] = None
    context = (
        AdmissionScope(live=frozenset({"dep"}) if live_only else frozenset()),
        frozenset(),
    )
    facts = _KnownFacts(catalogue, {}, context)
    candidates = (one, two, three, yanked)
    assert [facts.identify(candidate) for candidate in candidates] == [1, 2, 3, 4]

    encoded = facts.encode("dep", Range[int].full())

    assert {token for token in range(6) if token in encoded} == (
        {1, 3} if live_only else {1, 3, 4}
    )
    assert facts.encode("dep", Range[int].empty()).is_empty
    assert catalogue.facts == {two: None}


def test_context_limit_preserves_the_unproven_context() -> None:
    search = Search(Catalogue((Choice("dep", 1),)), max_steps=0)
    context = (AdmissionScope(), frozenset())

    with pytest.raises(ResolutionLimitError, match="exceeded 0 iterations"):
        search.check_context(context)
    assert not search.refuted
    assert not search.possible


def test_proofless_context_error_remains_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search = Search(Catalogue(()))
    context = (AdmissionScope(), frozenset())

    def stop(*_args: object, **_kwargs: object) -> None:
        raise ResolutionError("context interrupted")

    monkeypatch.setattr(Resolver, "resolve", stop)
    with pytest.raises(IncompleteAdmissionError, match="context check stopped"):
        search.check_context(context)
    assert not search.refuted
    assert not search.possible


@pytest.mark.parametrize("refresh", [False, True])
def test_metadata_growth_refreshes_only_the_requested_policy(refresh: bool) -> None:
    live = Choice("dep", 1)
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((live, yanked))
    search = Search(catalogue, refresh=refresh)
    query = AdmissionScope[Choice](live=frozenset({"dep"}), target="dep")
    search.record_failure(query, IncompleteAdmissionError("metadata unavailable"))
    catalogue.facts[live] = Data({})
    visits = []

    def attempt(scope: AdmissionScope[Choice]) -> dict[str, Choice]:
        visits.append(scope)
        if scope.target:
            return {"dep": live}

        assert search.check(yanked, {}, scope) is AdmissionStatus.INCOMPLETE
        return {}

    result = search.run(attempt)
    assert result == ({"dep": live} if refresh else {})
    assert len(visits) == (2 if refresh else 1)


def test_terminal_query_error_preserves_its_budget_and_classification() -> None:
    catalogue = Catalogue((Choice("dep", 1), Choice("dep", 1, yanked=True)))
    search = Search(catalogue)
    selected = {"dep": catalogue.items[1]}

    def attempt(scope: AdmissionScope[Choice]) -> dict[str, Choice]:
        if scope.target:
            raise ResolutionLimitError("owned query budget exhausted")

        search.check(selected["dep"], selected, scope)
        return selected

    with pytest.raises(ResolutionLimitError, match="owned query budget exhausted"):
        search.run(attempt)
    assert not search.outcomes


@pytest.mark.parametrize("base_version", [1, 2])
def test_an_extra_keeps_its_exact_base_identity_in_a_known_fact_proof(
    base_version: int,
) -> None:
    base = Choice("dep", base_version, yanked=True)
    extra = Choice("dep[feature]", 1, yanked=True)
    live = Choice("dep", 1)
    catalogue = Catalogue((base, extra, live))
    catalogue.facts[extra] = Data({})
    search = Search(catalogue)
    search.roots = {"dep[feature]": Range.singleton(1)}
    selected = {"dep[feature]": extra, "dep": base}
    statuses = []

    def attempt(scope: AdmissionScope[Choice]) -> dict[str, Choice]:
        if scope.target:
            raise ResolutionError("live extra metadata was rejected")

        statuses.append(search.check(extra, selected, scope))
        return selected

    assert search.run(attempt) == selected
    expected = (
        AdmissionStatus.ALLOWED if base_version == 1 else AdmissionStatus.IMPOSSIBLE
    )
    assert statuses == [expected]
    assert search.stats.rounds > 0


def test_shared_provider_does_not_prepare_a_self_authorizing_yank() -> None:
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((yanked,))
    catalogue.metadata[yanked] = Data({}, (Pin("dep", 1),))
    search = CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})

    with pytest.raises(ResolutionError):
        search.run(FileSearchProvider(search).run_query)

    assert yanked not in catalogue.facts


def test_shared_provider_keeps_host_plan_policy_in_scoped_queries() -> None:
    high = Choice("app", 2)
    low = Choice("app", 1)
    catalogue = Catalogue((high, low))
    search = CatalogueAdmission(catalogue, {"app": Range.full()}, (), {})
    checked = []

    def admitted(candidate: Choice, selected: Mapping[str, Choice]) -> bool:
        checked.append((candidate, dict(selected)))
        return candidate == low

    provider = FileSearchProvider(search, metadata_is_admitted=admitted)
    selected = search.run(provider.run_query)

    assert selected == {"app": low}
    assert (high, {"app": high}) in checked
    assert (low, {"app": low}) in checked


def test_selection_policy_keeps_conflicting_dependency_in_the_proof() -> None:
    app = Choice("app", 1)
    runtime = Choice("runtime", 1)
    catalogue = Catalogue((app, runtime, Choice("runtime", 2)))
    catalogue.metadata[app] = Data({"runtime": Range.singleton(2)})
    admission = CatalogueAdmission(
        catalogue, {"runtime": Range.singleton(1), "app": Range.full()}, (), {}
    )
    provider = FileSearchProvider(
        admission,
        metadata_is_admitted=lambda candidate, selected: (
            candidate != app or selected.get("runtime") != runtime
        ),
    )

    with pytest.raises(ResolutionError) as caught:
        provider.select()

    clauses = provider.project_requirements(caught.value.incompatibility)
    causes = {
        (cause.parent, cause.package) for cause in select_dependency_causes(clauses)
    }
    assert (None, "runtime") in causes
    assert ("app", "runtime") in causes


def test_shared_provider_requires_a_complete_failed_query() -> None:
    catalogue = Catalogue(())
    search = CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    provider = FileSearchProvider(search, query_is_complete=lambda _scope: False)

    with pytest.raises(IncompleteAdmissionError):
        provider.run_query(AdmissionScope())


def test_shared_provider_keeps_missing_metadata_incomplete() -> None:
    candidate = Choice("dep", 1)
    catalogue = Catalogue((candidate,))
    catalogue.unavailable.add(candidate)
    search = CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})

    with pytest.raises(IncompleteAdmissionError, match="metadata is unavailable"):
        FileSearchProvider(search).run_query(AdmissionScope())


@pytest.mark.parametrize(
    ("compact_tokens", "metadata_range"),
    [(False, Range.singleton(0)), (True, Range.between(0, 1))],
    ids=["points", "half-open-cells"],
)
def test_shared_provider_uses_the_host_resolver_factory(
    compact_tokens: bool, metadata_range: Range[int]
) -> None:
    candidate = Choice("app", 1)
    catalogue = Catalogue((candidate,))
    solver_inputs: list[tuple[int, Range[int]]] = []

    def make_solver(
        provider: ResolverProvider[FileSearchKey, int],
        limit: int,
        range_type: type[Range[int]],
    ) -> Resolver[FileSearchKey, int]:
        solver_inputs.append((limit, range_type.singleton(0)))
        return Resolver(provider, max_iterations=limit, range_type=range_type)

    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {}),
        resolver_factory=make_solver,
        compact_tokens=compact_tokens,
    )
    query = provider.new_query(AdmissionScope())

    assert query.solve_query() == {"app": candidate}
    assert solver_inputs == [(100_000, metadata_range)]

    token = query.identify(candidate)
    assert query.get_dependencies("app", token) == {
        FileMetadataKey(token): metadata_range
    }


def test_compact_queries_require_fixed_listings() -> None:
    admission = CatalogueAdmission(
        Catalogue(()), {}, (), {}, extend_exact_listings=True
    )

    with pytest.raises(ValueError, match="expandable file listings"):
        FileSearchProvider(admission, compact_tokens=True)


def test_incomplete_refresh_keeps_yanked_metadata_unprepared() -> None:
    live = Choice("dep", 1)
    yanked = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((live, yanked))
    catalogue.unavailable.add(live)
    provider = FileSearchProvider(
        CatalogueAdmission(
            catalogue,
            {"dep": Range.singleton(1)},
            [Pin("dep", 1)],
            {},
            refresh_incomplete=True,
        )
    )

    with pytest.raises(IncompleteAdmissionError):
        provider.select()

    assert yanked not in catalogue.facts
    assert provider.admission.outcomes
    assert set(provider.admission.outcomes.values()) == {AdmissionStatus.INCOMPLETE}


class FileChoice(Choice):
    """Distinguish two opaque file identities at the same package version."""

    __slots__ = ()

    def __eq__(self, other: object) -> bool:
        """Compare opaque file identity without equating version labels."""
        return self is other

    __hash__ = object.__hash__


class ExactCatalogue(Catalogue):
    """Refuse child enumeration while retaining its genuinely known identity."""

    def __init__(
        self,
        choices: tuple[Choice, ...],
        *,
        forbidden: frozenset[str] = frozenset({"child"}),
    ) -> None:
        super().__init__(choices)
        self.listed: list[str] = []
        self.bases: dict[Choice, Choice] = {}
        self.forbidden = forbidden

    def choices(self, package: str) -> tuple[Choice, ...]:
        self.listed.append(package)
        if package in self.forbidden:
            pytest.fail("exact child triggered an unrelated candidate listing")
        return super().choices(package)

    def base_candidate(self, candidate: Choice) -> Choice:
        return self.bases.get(candidate, Catalogue.base_candidate(candidate))


def test_compact_query_selects_a_known_exact_child_without_listing() -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data({"child": Range[int].full()})
    admission = CatalogueAdmission(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )
    provider = FileSearchProvider(admission, compact_tokens=True)

    selected = provider.select()

    assert selected["child"] is child
    assert "child" not in catalogue.listed


def test_new_resolver_preserves_a_registered_compact_file() -> None:
    child = FileChoice("child", 1)
    catalogue = ExactCatalogue(())
    admission = CatalogueAdmission(catalogue, {"child": Range[int].full()}, (), {})
    provider = FileSearchProvider(admission, compact_tokens=True)
    required = provider.encode_candidate(child, Range[int].full())

    result = provider.new_resolver(100).solve(
        (RootRequirement[FileSearchKey, int]("child", required),)
    )

    assert result.pins["child"] == provider.identify(child)
    assert catalogue.listed == []


@pytest.mark.parametrize("preferred_child", ["none", "same", "different"])
@pytest.mark.parametrize("closed", [False, True])
def test_exact_child_is_selected_without_listing_in_trials_and_fallback(
    preferred_child: str, closed: bool
) -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data({"child": Range[int].full()})
    preferred = {"parent": parent}
    observed: list[Choice] = []
    if preferred_child != "none":
        preferred["child"] = (
            child if preferred_child == "same" else FileChoice("child", 1)
        )

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        preferred_candidate=preferred.get,
        extend_exact_listings=False if closed else None,
        refresh_incomplete=closed,
        on_candidate_considered=observed.append,
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    ).solve()

    assert result.candidates == {"parent": parent, "child": child}
    assert result.candidates["child"] is child
    assert result.edges == (("parent", "child"),)
    assert catalogue.facts[child] == Data({})
    assert any(candidate is child for candidate in observed)
    assert "child" not in catalogue.listed


@pytest.mark.parametrize("unavailable", [False, True])
def test_exact_child_still_requires_available_valid_metadata(unavailable: bool) -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data({"child": Range[int].full()})
    if unavailable:
        catalogue.unavailable.add(child)
    else:
        catalogue.metadata[child] = None
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )

    error = IncompleteAdmissionError if unavailable else ResolutionError
    with pytest.raises(error):
        session.solve()

    assert "child" not in catalogue.listed


@pytest.mark.parametrize("preferred", [False, True])
@pytest.mark.parametrize("terminal", [False, True])
def test_exact_callback_error_preserves_classification_and_round_budget(
    preferred: bool, terminal: bool
) -> None:
    parent = Choice("parent", 1)
    catalogue = ExactCatalogue((parent,))
    error = ResolutionInvariantError("invalid exact edge") if terminal else ValueError()

    def exact_dependencies(_candidate: Choice) -> tuple[Choice, ...]:
        raise error

    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        preferred_candidate={"parent": parent}.get if preferred else None,
        exact_dependencies=exact_dependencies,
    )
    initial = session.remaining_rounds
    with pytest.raises(type(error)) as caught:
        session.solve()

    assert caught.value is error
    assert session.stats.rounds > 0
    assert session.remaining_rounds == initial - session.stats.rounds


@pytest.mark.parametrize("constraint", [False, True])
def test_exact_child_keeps_original_edge_and_input_bounds(constraint: bool) -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data(
        {
            "child": Range[int].full() if constraint else Range[int].singleton(2),
        }
    )
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {"child": Range[int].singleton(2)} if constraint else {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )

    with pytest.raises(ResolutionError):
        session.solve()

    assert child not in catalogue.facts
    assert "child" not in catalogue.listed


@pytest.mark.parametrize("duplicate", [False, True])
def test_exact_dependencies_are_conjunctive_at_equal_versions(duplicate: bool) -> None:
    parent = Choice("parent", 1)
    first = FileChoice("child", 1)
    second = first if duplicate else FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data({"child": Range[int].full()})
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: (
            (first, second) if candidate is parent else ()
        ),
    )

    if duplicate:
        assert session.solve().candidates == {"parent": parent, "child": first}
    else:
        with pytest.raises(ResolutionError):
            session.solve()
    assert "child" not in catalogue.listed


def test_different_parents_cannot_choose_distinct_files_at_one_version() -> None:
    first = Choice("first", 1)
    second = Choice("second", 1)
    child = FileChoice("child", 1)
    other = FileChoice("child", 1)
    catalogue = ExactCatalogue((first, second))
    catalogue.metadata[first] = Data({"child": Range[int].full()})
    catalogue.metadata[second] = Data({"child": Range[int].full()})
    exact = {first: (child,), second: (other,)}
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"first": Range[int].full(), "second": Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: exact.get(candidate, ()),
    )

    with pytest.raises(ResolutionError):
        session.solve()

    assert "child" not in catalogue.listed


def test_exact_dependency_requires_an_original_prepared_edge() -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )

    with pytest.raises(ResolutionInvariantError, match="no prepared dependency edge"):
        session.solve()

    assert child not in catalogue.facts
    assert "child" not in catalogue.listed


@pytest.mark.parametrize("live", [False, True])
def test_scoped_queries_preserve_exact_identity_and_live_restrictions(
    live: bool,
) -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1, yanked=live)
    other = FileChoice("child", 1)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data({"child": Range[int].full()})
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (Pin("child", 1),),
        {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )
    scope = (
        AdmissionScope[Choice](live=frozenset({"child"}))
        if live
        else AdmissionScope(fixed=frozenset({other}))
    )

    with pytest.raises(ResolutionError):
        session.provider.run_query(scope)

    assert child not in catalogue.facts
    assert "child" not in catalogue.listed


@pytest.mark.parametrize("compatible", [False, True])
@pytest.mark.parametrize("forbid_listing", [False, True])
def test_known_fact_proofs_retain_exact_identity_without_preparation(
    compatible: bool,
    forbid_listing: bool,
) -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    other = child if compatible else FileChoice("child", 1)
    catalogue = (
        ExactCatalogue((parent,))
        if forbid_listing
        else Catalogue((parent, child, other))
    )
    catalogue.facts[parent] = Data({"child": Range[int].full()})
    catalogue.facts[child] = Data({})
    catalogue.facts[other] = Data({})
    search = CatalogueAdmission(
        catalogue,
        {"parent": Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )
    context = (AdmissionScope[Choice](), frozenset({parent, other}))
    before = dict(catalogue.facts)
    search.check_context(context)

    assert (context in search.refuted) is not compatible
    assert (context in search.possible) is compatible
    assert catalogue.facts == before
    if isinstance(catalogue, ExactCatalogue):
        assert "child" not in catalogue.listed


@pytest.mark.parametrize("pin_source", ["none", "input", "parent"])
def test_exact_withdrawn_child_still_needs_original_pin_permission(
    pin_source: str,
) -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1, yanked=True)
    catalogue = ExactCatalogue((parent,))
    catalogue.metadata[parent] = Data(
        {"child": Range[int].full()},
        (Pin("child", 1),) if pin_source == "parent" else (),
    )
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (Pin("child", 1),) if pin_source == "input" else (),
        {},
        exact_dependencies=lambda candidate: (child,) if candidate is parent else (),
    )

    if pin_source == "none":
        with pytest.raises(ResolutionError):
            session.solve()
        assert child not in catalogue.facts
    else:
        result = session.solve()
        assert result.candidates == {"parent": parent, "child": child}
        assert result.admission_sources["child"]
        assert session.provider.admission.outcomes
        assert session.provider.admission.possible
    assert "child" not in catalogue.listed


@pytest.mark.parametrize("compatible", [False, True])
def test_frozen_extra_base_coupling_preserves_exact_identity(compatible: bool) -> None:
    extra = FileChoice("child[feature]", 1)
    child = FileChoice("child", 1)
    other = child if compatible else FileChoice("child", 1)
    catalogue = ExactCatalogue((extra,))
    catalogue.bases[extra] = child
    catalogue.facts[extra] = Data({"child": Range[int].full()})
    catalogue.facts[child] = Data({})
    search = CatalogueAdmission(
        catalogue,
        {extra.package: Range[int].full()},
        (),
        {},
        exact_dependencies=lambda candidate: (other,) if candidate is extra else (),
    )
    context = (AdmissionScope[Choice](), frozenset({extra, child}))
    search.check_context(context)

    assert (context in search.refuted) is not compatible
    assert (context in search.possible) is compatible
    assert "child" not in catalogue.listed


@pytest.mark.parametrize("bound_before_exact", [False, True])
def test_known_fact_proof_allows_unlisted_exact_files(bound_before_exact: bool) -> None:
    parent = Choice("parent", 1)
    sibling = Choice("sibling", 1)
    child = FileChoice("child", 1)
    full = Range[int].full()
    roots = {"parent": full, "unused": full}
    if bound_before_exact:
        roots["child"] = full
    catalogue = ExactCatalogue(
        (parent, sibling), forbidden=frozenset({"child", "unused"})
    )
    catalogue.facts[parent] = Data({"child": full, "sibling": full})
    catalogue.facts[sibling] = Data({"child": full})
    search = CatalogueAdmission(
        catalogue,
        roots,
        (),
        {},
        exact_dependencies=lambda file: (child,) if file == parent else (),
        extend_exact_listings=True,
    )
    context = (AdmissionScope[Choice](), frozenset({parent, sibling}))

    search.check_context(context)

    assert context in search.possible
    assert context not in search.refuted
    assert child not in catalogue.facts


def test_ordinary_file_query_cannot_choose_an_unlisted_file_without_its_owner() -> None:
    parent = Choice("parent", 1)
    child = FileChoice("child", 1)
    full = Range[int].full()
    catalogue = Catalogue((parent,))
    catalogue.facts[parent] = Data({"child": full})
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": full},
        (),
        {},
        exact_dependencies=lambda file: (child,) if file == parent else (),
    )
    assert session.solve().candidates == {"parent": parent, "child": child}

    query = session.provider.new_query(AdmissionScope())
    token = query.identify(child)
    domain = Range[int].singleton(token)
    assert token in query.encode_range("child", full)
    assert query.choose_version("child", domain) is None


@pytest.mark.parametrize("with_extra", [False, True])
def test_unrelated_exact_edge_does_not_suppress_a_working_live_alternative(
    with_extra: bool,
) -> None:
    parent = Choice("parent", 1)
    yanked = FileChoice("child", 1, yanked=True)
    live = FileChoice("child", 1)
    base = FileChoice("auxiliary", 1)
    auxiliary = FileChoice("auxiliary[feature]", 1) if with_extra else base
    catalogue = ExactCatalogue(
        (parent, yanked, live),
        forbidden=frozenset({base.package, auxiliary.package}),
    )
    catalogue.metadata[parent] = Data(
        {"child": Range[int].full(), auxiliary.package: Range[int].full()}
    )
    exact = {parent: (auxiliary,)}
    if with_extra:
        catalogue.bases[auxiliary] = base
        catalogue.metadata[auxiliary] = Data({base.package: Range[int].full()})
        exact[auxiliary] = (base,)
    result = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (Pin("child", 1),),
        {},
        exact_dependencies=lambda candidate: exact.get(candidate, ()),
    ).solve()

    expected = {"parent": parent, "child": live, auxiliary.package: auxiliary}
    if with_extra:
        expected[base.package] = base
    assert result.candidates == expected
    assert yanked not in catalogue.facts
    assert "child" in catalogue.listed
    assert "auxiliary" not in catalogue.listed


def test_frozen_proof_keeps_normal_order_for_an_unrefined_dependency() -> None:
    first = FileChoice("parent", 2)
    second = FileChoice("parent", 1)
    catalogue = Catalogue((first, second))
    catalogue.facts[first] = Data({})
    catalogue.facts[second] = Data({})
    context = (AdmissionScope[Choice](), frozenset())
    provider = _KnownFacts(
        catalogue, {}, context, exact_dependencies=lambda _candidate: ()
    )
    allowed = provider.encode("parent", Range[int].full())
    before = dict(catalogue.facts)

    result = Resolver(provider).resolve({"parent": allowed})

    assert provider.items[result["parent"]] is first
    assert catalogue.facts == before


@pytest.mark.parametrize("pinned", [False, True])
def test_exact_withdrawn_extra_keeps_base_identity_and_pin_permission(
    pinned: bool,
) -> None:
    parent = Choice("parent", 1)
    extra = FileChoice("child[feature]", 1, yanked=True)
    child = FileChoice("child", 1, yanked=True)
    catalogue = ExactCatalogue(
        (parent,), forbidden=frozenset({"child", "child[feature]"})
    )
    catalogue.bases[extra] = child
    catalogue.metadata[parent] = Data({extra.package: Range[int].full()})
    catalogue.metadata[extra] = Data({"child": Range[int].singleton(1)})
    exact = {parent: (extra,), extra: (child,)}
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (Pin("child", 1),) if pinned else (),
        {},
        exact_dependencies=lambda candidate: exact.get(candidate, ()),
    )

    if pinned:
        result = session.solve()
        assert result.candidates == {
            "parent": parent,
            extra.package: extra,
            "child": child,
        }
        assert result.admission_sources["child"]
    else:
        with pytest.raises(ResolutionError):
            session.solve()
        assert extra not in catalogue.facts
        assert child not in catalogue.facts
    assert not {"child", extra.package}.intersection(catalogue.listed)


def test_exact_extra_cannot_require_a_different_base_file() -> None:
    parent = Choice("parent", 1)
    extra = FileChoice("child[feature]", 1, yanked=True)
    child = FileChoice("child", 1, yanked=True)
    other = FileChoice("child", 1, yanked=True)
    catalogue = ExactCatalogue(
        (parent,), forbidden=frozenset({"child", "child[feature]"})
    )
    catalogue.bases[extra] = child
    catalogue.metadata[parent] = Data({extra.package: Range[int].full()})
    catalogue.metadata[extra] = Data({"child": Range[int].full()})
    exact = {parent: (extra,), extra: (other,)}
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full()},
        (Pin("child", 1),),
        {},
        exact_dependencies=lambda candidate: exact.get(candidate, ()),
    )

    with pytest.raises(ResolutionError):
        session.solve()

    assert child not in catalogue.facts
    assert other not in catalogue.facts
    assert not {"child", extra.package}.intersection(catalogue.listed)


def test_new_metadata_revises_permission_for_unchanged_choices() -> None:
    app = Choice("app", 1)
    dep = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((app, dep))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)}, (Pin("dep", 1),))
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {})
    )
    app_token, dep_token = provider.identify(app), provider.identify(dep)
    decisions = {"app": app_token, "dep": dep_token}

    provider.receive_decision_scan_hint({}, decisions)
    assert not provider.is_ready(FileMetadataKey(dep_token))

    catalogue.prepare(app)
    provider.receive_decision_scan_hint({}, decisions)
    assert provider.is_ready(FileMetadataKey(dep_token))


def test_changed_parent_revokes_permission_with_unchanged_metadata() -> None:
    old, new = Choice("app", 1), Choice("app", 2)
    dep = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((new, old, dep))
    catalogue.metadata[new] = Data({"dep": Range.singleton(1)}, (Pin("dep", 1),))
    catalogue.metadata[old] = Data({"dep": Range.singleton(1)})
    catalogue.prepare(new)
    catalogue.prepare(old)
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {})
    )
    old_token, new_token, dep_token = map(provider.identify, (old, new, dep))
    decisions = {"app": new_token, "dep": dep_token}

    provider.receive_decision_scan_hint({}, decisions)
    assert provider.is_ready(FileMetadataKey(dep_token))

    decisions["app"] = old_token
    provider.receive_decision_scan_hint({}, decisions)
    assert not provider.is_ready(FileMetadataKey(dep_token))


def excludes_assignment(
    clauses: list[Incompatibility[FileSearchKey, int]],
    assignments: Mapping[FileSearchKey, int],
) -> bool:
    return any(
        all(
            term.package in assignments
            and term.satisfies(Range.singleton(assignments[term.package]))
            for term in clause.terms
        )
        for clause in clauses
    )


def test_final_metadata_rejection_does_not_depend_on_unrelated_choices() -> None:
    bad, old, new = Choice("bad", 1), Choice("other", 1), Choice("other", 2)
    catalogue = Catalogue((bad, old, new))
    catalogue.metadata[bad] = None
    provider = FileSearchProvider(
        CatalogueAdmission(
            catalogue, {"bad": Range.full(), "other": Range.full()}, (), {}
        )
    )
    bad_token, old_token, new_token = map(provider.identify, (bad, old, new))
    provider.receive_decision_scan_hint({}, {"bad": bad_token, "other": old_token})
    metadata = FileMetadataKey(bad_token)
    assert provider.choose_version(metadata, Range.full()) is None
    clauses = provider.consume_pending_clauses()

    for other in (old_token, new_token):
        assert excludes_assignment(
            clauses, {"bad": bad_token, "other": other, metadata: 0}
        )


def test_unavailable_metadata_has_no_permanent_rejection_proof() -> None:
    bad = Choice("bad", 1)
    catalogue = Catalogue((bad,))
    catalogue.unavailable.add(bad)
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"bad": Range.full()}, (), {})
    )
    token = provider.identify(bad)
    provider.receive_decision_scan_hint({}, {"bad": token})
    metadata = FileMetadataKey(token)

    assert provider.choose_version(metadata, Range.full()) is None
    assert provider.incomplete
    assert not excludes_assignment(
        provider.consume_pending_clauses(), {"bad": token, metadata: 0}
    )


def test_contextual_metadata_refusal_keeps_its_selected_parent_guard() -> None:
    bad, old, new = Choice("bad", 1), Choice("other", 1), Choice("other", 2)
    catalogue = Catalogue((bad, old, new))
    provider = FileSearchProvider(
        CatalogueAdmission(
            catalogue, {"bad": Range.full(), "other": Range.full()}, (), {}
        ),
        metadata_is_admitted=lambda candidate, selected: selected["other"].version == 2,
    )
    bad_token, old_token, new_token = map(provider.identify, (bad, old, new))
    provider.receive_decision_scan_hint({}, {"bad": bad_token, "other": old_token})
    metadata = FileMetadataKey(bad_token)
    assert provider.choose_version(metadata, Range.full()) is None
    clauses = provider.consume_pending_clauses()

    assert excludes_assignment(
        clauses, {"bad": bad_token, "other": old_token, metadata: 0}
    )
    assert not excludes_assignment(
        clauses, {"bad": bad_token, "other": new_token, metadata: 0}
    )


@pytest.mark.parametrize("versions", [(1, 2), (2, 1)])
def test_input_pin_matches_do_not_survive_a_search(versions: tuple[int, int]) -> None:
    dep = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((dep,))
    pins = [Pin("dep", versions[0])]
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, pins, {})
    )

    for version in versions:
        pins[0] = Pin("dep", version)
        if version == dep.version:
            assert provider.select() == {"dep": dep}
        else:
            with pytest.raises(ResolutionError):
                provider.select()


def test_yanked_root_waits_for_the_first_matching_parent_pin() -> None:
    dep = Choice("dep", 1, yanked=True)
    other = Choice("other", 1)
    grant = Choice("grant", 1)
    later = Choice("later", 1)
    choices = (dep, other, grant, later)
    catalogue = Catalogue(choices)
    catalogue.facts[other] = Data({"dep": Range.singleton(2)}, (Pin("dep", 2),))
    catalogue.facts[grant] = Data({"dep": Range.singleton(1)}, (Pin("dep", 1),))
    catalogue.facts[later] = Data({"dep": Range.singleton(1)}, (Pin("dep", 1),))
    catalogue.facts[dep] = Data({"grant": Range.singleton(1)}, (Pin("grant", 1),))
    roots = {item.package: Range[int].full() for item in choices}
    provider = FileSearchProvider(CatalogueAdmission(catalogue, roots, (), {}))
    decisions = {item.package: provider.identify(item) for item in choices}
    key = YankAdmissionKey(decisions["dep"])

    provider.receive_decision_scan_hint({}, decisions)
    proof = provider.choose_version(key, Range[int].full())

    assert proof is not None
    assert provider.get_dependencies(key, proof) == {
        "grant": Range.singleton(decisions["grant"])
    }


@pytest.mark.parametrize("direct", [False, True])
def test_input_pin_needs_a_path_to_a_transitive_yank(*, direct: bool) -> None:
    app = Choice("app", 1)
    dep = Choice("dep", 1, yanked=True)
    catalogue = Catalogue((app, dep))
    catalogue.facts[app] = Data({"dep": Range.full()})
    roots = {"app": Range[int].full()}
    if direct:
        roots["dep"] = Range.full()

    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, roots, (Pin("dep", 1),), {})
    )
    app_token, dep_token = provider.identify(app), provider.identify(dep)
    key = YankAdmissionKey(dep_token)

    provider.receive_decision_scan_hint({}, {"app": app_token, "dep": dep_token})
    proof = provider.choose_version(key, Range[int].full())

    assert proof is not None
    expected = {} if direct else {"app": Range.singleton(app_token)}
    assert provider.get_dependencies(key, proof) == expected


def test_yanked_parents_prove_the_next_yank_and_reach_live_children() -> None:
    app = Choice("app", 1)
    first = Choice("first", 1, yanked=True)
    second = Choice("second", 1, yanked=True)
    leaf = Choice("leaf", 1)
    catalogue = Catalogue((app, first, second, leaf))
    catalogue.facts[app] = Data({"first": Range.singleton(1)}, (Pin("first", 1),))
    catalogue.facts[first] = Data({"second": Range.singleton(1)}, (Pin("second", 1),))
    catalogue.facts[second] = Data({"leaf": Range.full()})
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {})
    )
    decisions = {item.package: provider.identify(item) for item in catalogue.items}
    key = YankAdmissionKey(decisions["second"])

    provider.receive_decision_scan_hint({}, decisions)
    proof = provider.choose_version(key, Range[int].full())

    assert proof is not None
    assert provider.get_dependencies(key, proof) == {
        "app": Range.singleton(decisions["app"]),
        "first": Range.singleton(decisions["first"]),
    }
    assert provider.is_ready(FileMetadataKey(decisions["leaf"]))


def test_live_grounding_marks_only_reachable_metadata_ready() -> None:
    app, middle, leaf, orphan = (
        Choice(name, 1) for name in ("app", "middle", "leaf", "orphan")
    )
    catalogue = Catalogue((app, middle, leaf, orphan))
    catalogue.metadata[app] = Data({"middle": Range.singleton(1)})
    catalogue.metadata[middle] = Data(
        {"leaf": Range.singleton(1), "app": Range.singleton(1)}
    )
    catalogue.metadata[orphan] = Data({"leaf": Range.singleton(1)})
    for candidate in (app, middle, leaf, orphan):
        catalogue.prepare(candidate)
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {})
    )
    app_token, middle_token, leaf_token, orphan_token = map(
        provider.identify, (app, middle, leaf, orphan)
    )
    provider.receive_decision_scan_hint(
        {},
        {
            "app": app_token,
            "middle": middle_token,
            "leaf": leaf_token,
            "orphan": orphan_token,
        },
    )

    assert provider.is_ready(FileMetadataKey(app_token))
    assert provider.is_ready(FileMetadataKey(middle_token))
    assert provider.is_ready(FileMetadataKey(leaf_token))
    assert not provider.is_ready(FileMetadataKey(orphan_token))


def test_cached_rejections_skip_choices_with_one_permanent_clause() -> None:
    bad, older, good = (Choice("dep", version) for version in (3, 2, 1))
    catalogue = Catalogue((bad, older, good))
    catalogue.facts.update({bad: None, older: None})
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    )
    domain = provider.encode_range("dep", Range.full())

    assert provider.choose_version("dep", domain) == provider.identify(good)
    clauses = provider.consume_pending_clauses()
    assert len(clauses) == 1
    for candidate in (bad, older):
        assert excludes_assignment(clauses, {"dep": provider.identify(candidate)})
    assert not excludes_assignment(clauses, {"dep": provider.identify(good)})


def test_cached_exact_rejection_retains_its_permanent_cause() -> None:
    bad = Choice("dep", 1)
    catalogue = Catalogue((bad,))
    catalogue.facts[bad] = None
    provider = FileSearchProvider(
        CatalogueAdmission(
            catalogue,
            {"dep": Range.full()},
            (),
            {},
            exact_dependencies=lambda candidate: (),
        )
    )
    token = provider.identify(bad)

    assert provider.choose_version("dep", Range.singleton(token)) is None
    assert excludes_assignment(provider.consume_pending_clauses(), {"dep": token})


def test_unknown_metadata_keeps_its_candidate_available() -> None:
    unknown, old = Choice("dep", 2), Choice("dep", 1)
    catalogue = Catalogue((unknown, old))
    catalogue.unavailable.add(unknown)
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    )
    domain = provider.encode_range("dep", Range.full())

    assert provider.choose_version("dep", domain) == provider.identify(unknown)
    assert not provider.consume_pending_clauses()


@pytest.mark.parametrize("versions", [(), (1,), (1, 2), (1, 2, 3)])
def test_choice_priority_preserves_empty_forced_and_wide_domains(
    versions: tuple[int, ...],
) -> None:
    choices = tuple(Choice("dep", version) for version in range(1, 5))
    catalogue = Catalogue(choices)
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    )
    tokens = {choice.version: provider.identify(choice) for choice in choices}
    allowed = Range[int].from_versions(tokens[version] for version in versions)

    assert provider.prioritize("dep", allowed, {})[2] == min(len(versions), 2)


def test_choice_priority_counts_only_matching_package_identities() -> None:
    dep, unrelated, other = Choice("dep", 1), Choice("other", 1), Choice("dep", 2)
    catalogue = Catalogue((dep, unrelated, other))
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    )
    first = provider.identify(dep)
    foreign = provider.identify(unrelated)
    full = Range[int].full()
    assert provider.prioritize("dep", full, {})[2] == 1

    second = provider.identify(other)

    assert provider.prioritize("dep", full, {})[2] == 2
    assert provider.prioritize("dep", Range.singleton(foreign), {})[2] == 0
    assert provider.prioritize("dep", Range.between(foreign, second + 1), {})[2] == 1
    assert provider.prioritize("dep", Range.between(first, second + 1), {})[2] == 2


def test_choice_priority_respects_custom_token_membership() -> None:
    class OddTokens(Range[int]):
        @override
        def __contains__(self, token: object) -> bool:
            return isinstance(token, int) and token % 2 == 1

    choices = tuple(Choice("dep", version) for version in (1, 2, 3))
    provider = FileSearchProvider(
        CatalogueAdmission(Catalogue(choices), {"dep": Range.full()}, (), {})
    )
    for choice in choices[:2]:
        provider.identify(choice)

    allowed = OddTokens.full()
    assert provider.prioritize("dep", allowed, {})[2] == 1

    provider.identify(choices[2])
    assert provider.prioritize("dep", allowed, {})[2] == 2


def test_metadata_dependency_cache_keeps_maps_independent_and_scopes_fresh() -> None:
    app, live, yanked = (
        Choice("app", 1),
        Choice("dep", 1),
        Choice("dep", 2, yanked=True),
    )

    class ObservedCatalogue(Catalogue):
        def __init__(self) -> None:
            super().__init__((app, live, yanked))
            self.order_reads = 0

        @override
        def ordered(self, package: str, allowed: Range[int]) -> list[Choice]:
            self.order_reads += 1
            return super().ordered(package, allowed)

    catalogue = ObservedCatalogue()
    catalogue.metadata[app] = Data({"dep": Range.full()})
    catalogue.prepare(app)
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {})
    )
    metadata = FileMetadataKey(provider.identify(app))
    first = provider.get_dependencies(metadata, 0)
    expected = dict(first)
    first.clear()

    assert provider.get_dependencies(metadata, 0) == expected
    assert catalogue.order_reads == 1

    scoped = provider.new_query(AdmissionScope(live=frozenset({"dep"})))
    restricted = scoped.get_dependencies(metadata, 0)
    assert provider.identify(live) in restricted["dep"]
    assert provider.identify(yanked) not in restricted["dep"]
    assert catalogue.order_reads == 2


def test_empty_metadata_dependencies_are_cached_without_exposing_the_cache() -> None:
    app = Choice("app", 1)
    catalogue = Catalogue((app,))
    catalogue.prepare(app)
    calls = 0

    def exact(candidate: Choice) -> tuple[Choice, ...]:
        nonlocal calls
        assert candidate == app
        calls += 1
        return ()

    provider = FileSearchProvider(
        CatalogueAdmission(
            catalogue, {"app": Range.full()}, (), {}, exact_dependencies=exact
        )
    )
    metadata = FileMetadataKey(provider.identify(app))
    first = provider.get_dependencies(metadata, 0)
    first["injected"] = Range.full()

    assert provider.get_dependencies(metadata, 0) == {}
    assert calls == 1


@pytest.mark.parametrize(
    "failure",
    [
        ResolutionError(
            "dependency of the listing failed",
            Incompatibility([], cause=IncompatibilityCause.NO_VERSIONS),
        ),
        ResolutionError(""),
        ResolutionLimitError("listing failed at the work limit"),
    ],
)
def test_host_listing_failure_cannot_prove_a_prepared_query_impossible(
    failure: ResolutionError,
) -> None:

    class BrokenListing(Catalogue):
        @override
        def choices(self, package: str) -> tuple[Choice, ...]:
            raise failure

    session = CandidateResolution.from_catalogue(
        BrokenListing(()), {"dep": Range.full()}, (), {}
    )
    if isinstance(failure, ResolutionLimitError):
        with pytest.raises(ResolutionLimitError) as stopped:
            session.solve()
        assert stopped.value is failure
    else:
        with pytest.raises(IncompleteAdmissionError) as caught:
            session.solve()
        assert caught.value.__cause__ is failure
        detail = f": {failure}" if str(failure) else ""
        assert (
            str(caught.value) == f"yanked dependency resolution is incomplete{detail}"
        )


def test_refused_metadata_cannot_supply_proxy_dependencies() -> None:
    candidate = Choice("dep", 1)
    catalogue = Catalogue((candidate,))
    catalogue.facts[candidate] = None
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    )
    metadata = FileMetadataKey(provider.identify(candidate))

    with pytest.raises(ResolutionInvariantError, match="no prepared metadata"):
        provider.get_dependencies(metadata, 0)


def test_missing_root_listing_is_incomplete_even_when_the_domain_is_empty() -> None:
    catalogue = Catalogue(())
    catalogue.missing_listings.add("dep")
    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"dep": Range.full()}, (), {})
    )

    assert not provider.has_satisfying_version("dep", Range.full())
    with pytest.raises(IncompleteAdmissionError, match="unavailable"):
        provider.select()


def test_exact_token_uses_the_registered_integer_for_equivalent_ranges() -> None:
    class PointRange(Range[int]):
        pass

    candidate = Choice("dep", 1)
    catalogue = Catalogue((candidate,))
    provider = FileSearchProvider(
        CatalogueAdmission(
            catalogue, {"dep": Range.full()}, (), {}, exact_dependencies=lambda _: ()
        )
    )
    token = provider.identify(candidate)
    assert token == 1
    for allowed in (PointRange.singleton(token), Range[int].singleton(version=True)):
        chosen = provider.choose_version("dep", allowed)
        assert type(chosen) is int
        assert chosen == token
    assert provider.choose_version("dep", PointRange.singleton(7)) is None

    unrelated = provider.identify(Choice("another", 1))
    assert provider.choose_version("dep", Range.singleton(unrelated)) is None
