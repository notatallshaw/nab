import gc
import sys
import weakref
from collections.abc import Mapping

import pytest

from nab_candidates._compat import override
from nab_candidates.admission import (
    AdmissionScope,
    IncompleteAdmissionError,
)
from nab_candidates.file_search import (
    CatalogueAdmission,
    FileMetadataKey,
    FileSearchProvider,
    YankAdmissionKey,
)
from nab_candidates.resolution import (
    CandidateResolution,
    _PreferredProvider,
    _PreferredTokens,
)
from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
)
from nab_resolver.ranges import Range

from .catalogue_fixtures import Catalogue, Choice, Data, Pin


class ObservedCatalogue(Catalogue):
    """Record whether a preferred trial queried the full candidate listing."""

    def __init__(self, choices: tuple[Choice, ...]) -> None:
        super().__init__(choices)
        self.listed: list[str] = []

    def choices(self, package: str) -> tuple[Choice, ...]:
        self.listed.append(package)
        return super().choices(package)


def test_live_trial_retains_the_host_model_policy() -> None:
    newer, older = Choice("app", 2), Choice("app", 1)
    catalogue = Catalogue((newer, older))
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.full()},
        (),
        {},
        selection_policy=lambda selected: selected["app"] == older,
        try_live=True,
    )

    assert session.solve().candidates == {"app": older}


def test_live_trial_checks_the_complete_host_model_once() -> None:
    app, dep = Choice("app", 1), Choice("dep", 1)
    catalogue = Catalogue((app, dep))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)})
    observed: list[dict[str, Choice]] = []

    def policy(selected: Mapping[str, Choice]) -> bool:
        observed.append(dict(selected))
        return True

    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range.full()}, (), {}, selection_policy=policy, try_live=True
    )

    assert session.solve().candidates == {"app": app, "dep": dep}
    assert observed == [{"app": app, "dep": dep}]


@pytest.mark.parametrize("allowed", [True, False])
def test_live_trial_keeps_candidate_specific_admission_checks(*, allowed: bool) -> None:
    app, dep = Choice("app", 1), Choice("dep", 1)
    catalogue = Catalogue((app, dep))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)})
    observed: list[Choice] = []

    def policy(candidate: Choice, selected: Mapping[str, Choice]) -> bool:
        assert selected == {"app": app, "dep": dep}
        observed.append(candidate)
        return allowed

    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {}),
        metadata_is_admitted=policy,
    )
    session = CandidateResolution(provider, try_live=True)

    if allowed:
        assert session.solve().candidates == {"app": app, "dep": dep}
        assert set(observed) == {app, dep}
    else:
        assert session.try_live_candidates() is None
        assert len(observed) == 1


@pytest.mark.parametrize("try_live", [False, True])
def test_extra_reaches_dependencies_declared_only_by_its_base(try_live: bool) -> None:
    extra, base = Choice("app[x]", 1), Choice("app", 1)
    newer, older = Choice("lib", 2), Choice("lib", 1)
    catalogue = Catalogue((extra, base, newer, older))
    catalogue.metadata[base] = Data({"lib": Range.full()})
    observed: list[dict[str, Choice]] = []

    def allow(selected: Mapping[str, Choice]) -> bool:
        observed.append(dict(selected))
        return selected["lib"] == older

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app[x]": Range.full()},
        (),
        {},
        selection_policy=allow,
        try_live=try_live,
    ).solve()

    assert result.candidates == {"app[x]": extra, "app": base, "lib": older}
    assert set(result.edges) == {("app[x]", "app"), ("app", "lib")}
    assert all(set(model) == set(result.candidates) for model in observed)


def test_extra_base_metadata_can_supply_a_pin_for_a_withdrawn_dependency() -> None:
    extra, base = Choice("app[x]", 1), Choice("app", 1)
    yanked = Choice("lib", 1, yanked=True)
    catalogue = Catalogue((extra, base, yanked))
    catalogue.metadata[base] = Data({"lib": Range.singleton(1)}, (Pin("lib", 1),))

    result = CandidateResolution.from_catalogue(
        catalogue, {"app[x]": Range.full()}, (), {}, try_live=True
    ).solve()

    assert result.candidates == {"app[x]": extra, "app": base, "lib": yanked}
    assert result.admission_sources == {"lib": (f"app==1 requires {Pin('lib', 1)}",)}


@pytest.mark.parametrize("as_constraint", [False, True])
def test_live_trial_checks_extra_base_bounds_before_reading_its_metadata(
    *, as_constraint: bool
) -> None:
    extra = Choice("app[x]", 1)
    base = Choice("app", 2)
    catalogue = Catalogue((extra, base))
    catalogue.metadata[extra] = Data({"unused": Range.full()})
    roots = {"app[x]": Range.singleton(1)}
    constraints: dict[str, Range[int]] = {}
    (constraints if as_constraint else roots)["app"] = Range.singleton(2)
    session = CandidateResolution.from_catalogue(
        catalogue, roots, (), constraints, try_live=True
    )

    with pytest.raises(ResolutionError):
        session.solve()
    assert extra not in catalogue.facts
    assert Choice("app", 1) not in catalogue.facts
    assert not any(choice.package == "unused" for choice in catalogue.facts)


def test_live_trial_keeps_newer_parents_whose_pins_admit_a_withdrawn_child() -> None:
    newer, older = Choice("app", 2), Choice("app", 1)
    live, yanked = Choice("dep", 1), Choice("dep", 2, yanked=True)
    catalogue = Catalogue((newer, older, yanked, live))
    catalogue.metadata[newer] = Data({"dep": Range.singleton(2)}, (Pin("dep", 2),))
    catalogue.metadata[older] = Data({"dep": Range.singleton(1)})
    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"app": newer, "dep": yanked}
    assert older not in catalogue.facts


def test_missing_listing_cannot_establish_that_only_yanked_files_exist() -> None:
    cached = Choice("dep", 1, yanked=True)

    class OfflineCatalogue(Catalogue):
        def choices(self, package: str) -> tuple[Choice, ...]:
            self.missing_listings.add(package)
            return super().choices(package)

    catalogue = OfflineCatalogue((cached,))
    session = CandidateResolution.from_catalogue(
        catalogue, {"dep": Range.singleton(1)}, (Pin("dep", 1),), {}, try_live=True
    )

    with pytest.raises(IncompleteAdmissionError):
        session.solve()

    assert cached not in catalogue.facts


def test_live_trial_retains_input_pin_permission() -> None:
    yanked = Choice("dep", 2, yanked=True)
    catalogue = Catalogue((yanked,))
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"dep": Range.singleton(2)},
        (Pin("dep", 2),),
        {},
        try_live=True,
    )

    assert session.solve().candidates == {"dep": yanked}


def test_live_trial_uses_live_releases_without_reading_withdrawn_metadata() -> None:
    live, older = Choice("dep", 2), Choice("dep", 1)
    yanked = Choice("dep", 3, yanked=True)
    catalogue = Catalogue((yanked, live, older))
    session = CandidateResolution.from_catalogue(
        catalogue, {"dep": Range.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"dep": live}
    assert yanked not in catalogue.facts


def test_live_trial_does_not_restart_after_spending_the_shared_budget() -> None:
    app, dep = Choice("app", 1), Choice("dep", 1)
    catalogue = Catalogue((app, dep))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)})
    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range.full()}, (), {}, try_live=True, max_rounds=1
    )

    with pytest.raises(ResolutionLimitError):
        session.solve()
    assert session.remaining_rounds == 0


def test_live_trial_preserves_a_real_unsatisfiable_result() -> None:
    app = Choice("app", 1)
    catalogue = Catalogue((app,))
    catalogue.metadata[app] = Data({"missing": Range.full()})
    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range.full()}, (), {}, try_live=True
    )

    with pytest.raises(ResolutionError) as caught:
        session.solve()
    assert not isinstance(caught.value, ResolutionLimitError)


def test_unknown_metadata_does_not_hide_a_known_live_solution() -> None:
    newer, older, unknown = Choice("app", 2), Choice("app", 1), Choice("dep", 1)
    catalogue = Catalogue((newer, older, unknown))
    catalogue.metadata[newer] = Data({"dep": Range.singleton(1)})
    catalogue.unavailable.add(unknown)
    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"app": older}
    assert unknown not in catalogue.facts


def test_preferred_trial_checks_a_cached_plan_once() -> None:
    app, dep = Choice("app", 1), Choice("dep", 1)
    preferred = {"app": app, "dep": dep}
    catalogue = ObservedCatalogue((app, dep))
    catalogue.facts[app] = Data({"dep": Range.singleton(1)})
    catalogue.facts[dep] = Data({})
    observed: list[dict[str, Choice]] = []

    def policy(selected: Mapping[str, Choice]) -> bool:
        observed.append(dict(selected))
        return True

    session = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.full(), "dep": Range.full()},
        (),
        {},
        preferred_candidate=preferred.get,
        selection_policy=policy,
    )

    assert session.solve().candidates == preferred
    assert observed == [preferred]
    assert catalogue.listed == []


def test_preferred_trial_preserves_per_file_admission() -> None:
    app, dep = Choice("app", 1), Choice("dep", 1)
    preferred = {"app": app, "dep": dep}
    catalogue = ObservedCatalogue((app, dep))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)})
    observed: list[Mapping[str, Choice]] = []

    def policy(candidate: Choice, selected: Mapping[str, Choice]) -> bool:
        assert selected[candidate.package] == candidate
        observed.append(selected)
        return True

    provider = FileSearchProvider(
        CatalogueAdmission(catalogue, {"app": Range.full()}, (), {}),
        metadata_is_admitted=policy,
    )
    session = CandidateResolution(provider, preferred_candidate=preferred.get)

    result = session.solve()

    assert result.candidates == preferred
    assert observed == [{"app": app}, preferred]
    assert catalogue.listed == []


def test_cached_root_conflict_does_not_list_a_satisfied_root() -> None:
    client, app = Choice("client", 1), Choice("app", 1)
    catalogue = ObservedCatalogue((client, app))
    requested = Range.singleton(2)
    catalogue.choices("app")
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"client": Range.full(), "app": requested},
        (),
        {},
        preferred_candidate={"client": client}.get,
        extend_exact_listings=False,
        try_live=True,
    )

    initial_budget = session.remaining_rounds
    with pytest.raises(ResolutionError) as caught:
        session.solve()

    proof = caught.value.incompatibility
    assert proof is not None
    assert [
        requirement
        for clause in proof.walk()
        for requirement in session.provider.empty_requirements(clause)
    ] == [("app", requested)]
    assert "client" not in catalogue.listed
    assert session.stats.rounds > 0
    assert session.remaining_rounds == initial_budget - session.stats.rounds


def test_cached_yanked_root_can_still_satisfy_a_pin() -> None:
    app = Choice("app", 1, yanked=True)
    catalogue = Catalogue((app,))
    catalogue.choices("app")
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.singleton(1)},
        (Pin("app", 1),),
        {},
        preferred_candidate=lambda _: None,
        extend_exact_listings=False,
        try_live=True,
    )

    assert session.solve().candidates == {"app": app}


def test_cached_root_listing_can_grow_from_an_exact_dependency() -> None:
    app, dep = Choice("app", 1), Choice("dep", 2)
    catalogue = Catalogue((app,))
    catalogue.metadata[app] = Data({"dep": Range.singleton(2)})
    assert catalogue.choices("dep") == ()
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"dep": Range.full(), "app": Range.full()},
        (),
        {},
        preferred_candidate={"app": app}.get,
        exact_dependencies=lambda parent: (dep,) if parent == app else (),
        try_live=True,
    )

    assert session.solve().candidates == {"app": app, "dep": dep}


def test_failed_root_listing_cannot_prove_absence() -> None:
    catalogue = Catalogue(())
    catalogue.choices("app")
    catalogue.missing_listings.add("app")
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.full()},
        (),
        {},
        preferred_candidate=lambda _: None,
        extend_exact_listings=False,
        try_live=True,
    )

    with pytest.raises(IncompleteAdmissionError):
        session.solve()


def test_preferred_graph_needs_no_full_listing() -> None:
    app = Choice("app", 1)
    dep = Choice("dep", 1)
    catalogue = ObservedCatalogue((app, dep))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)})
    preferred = {"app": app, "dep": dep}

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.full()},
        (),
        {},
        preferred_candidate=preferred.get,
    ).solve()

    assert result.candidates == preferred
    assert result.edges == (("app", "dep"),)
    assert catalogue.listed == []
    assert set(catalogue.facts) == {app, dep}


@pytest.mark.parametrize("preferred_version", [1, 2])
def test_preferred_extra_respects_constraint_on_implicit_base(
    preferred_version: int,
) -> None:
    base = Choice("app", 1)
    extra = Choice("app[x]", 1)
    required_base = Choice("app", 2)
    required_extra = Choice("app[x]", 2)
    catalogue = ObservedCatalogue((base, extra, required_base, required_extra))
    preferred = {name: Choice(name, preferred_version) for name in ("app", "app[x]")}

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app[x]": Range.full()},
        (),
        {"app": Range.singleton(2)},
        preferred_candidate=preferred.get,
    ).solve()

    assert result.candidates == {"app[x]": required_extra, "app": required_base}
    assert base not in catalogue.facts
    assert bool(catalogue.listed) == (preferred_version == 1)


def test_preferred_refusal_keeps_full_domain_for_ordinary_search() -> None:
    app = Choice("app", 1)
    newer = Choice("app", 2)
    dep = Choice("dep", 1)
    replacement = Choice("dep", 2)
    catalogue = ObservedCatalogue((app, newer, dep, replacement))
    catalogue.metadata[app] = Data({"dep": Range.singleton(1)})
    catalogue.metadata[newer] = Data({"dep": Range.singleton(2)})

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.full(), "dep": Range.singleton(2)},
        (),
        {},
        preferred_candidate={"app": app, "dep": dep}.get,
    ).solve()

    assert result.candidates == {"app": newer, "dep": replacement}
    assert catalogue.listed
    assert set(catalogue.choices("dep")) == {dep, replacement}


def test_rejected_preference_does_not_make_ordinary_resolution_impossible() -> None:
    app = Choice("app", 1)
    other = Choice("app", 2)
    catalogue = ObservedCatalogue((app, other))
    catalogue.metadata[app] = None

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range.full()},
        (),
        {},
        preferred_candidate={"app": app}.get,
    ).solve()

    assert result.candidates == {"app": other}
    assert catalogue.facts[app] is None
    assert catalogue.listed


def test_preferred_trial_never_grants_withdrawal_permission() -> None:
    yanked = Choice("dep", 1, yanked=True)
    live = Choice("dep", 1)
    catalogue = ObservedCatalogue((yanked, live))

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"dep": Range.full()},
        (Pin("dep", 1),),
        {},
        preferred_candidate={"dep": yanked}.get,
    ).solve()

    assert result.candidates == {"dep": live}
    assert yanked not in catalogue.facts


def test_actual_unavailable_preference_cannot_authorize_a_withdrawn_file() -> None:
    live = Choice("dep", 1)
    yanked = Choice("dep", 1, yanked=True)
    catalogue = ObservedCatalogue((live, yanked))
    catalogue.unavailable.add(live)

    session = CandidateResolution.from_catalogue(
        catalogue,
        {"dep": Range.full()},
        (Pin("dep", 1),),
        {},
        preferred_candidate={"dep": live}.get,
    )
    with pytest.raises(IncompleteAdmissionError):
        session.solve()

    assert yanked not in catalogue.facts


def test_preferred_trial_spends_the_shared_budget_before_ordinary_search() -> None:
    app = Choice("app", 1)
    catalogue = ObservedCatalogue((app,))
    preference = CatalogueAdmission(
        catalogue, {"app": Range[int].full()}, (), {}, max_steps=1
    )
    session = CandidateResolution(
        FileSearchProvider(preference), preferred_candidate={"app": app}.get
    )

    with pytest.raises(ResolutionLimitError):
        session.solve()

    assert preference.remaining == 0
    assert session.stats.rounds == 1
    assert catalogue.listed == []


def test_preferred_metadata_terminal_error_is_not_a_refused_trial() -> None:
    error = ResolutionInvariantError("invalid prepared metadata")

    class FaultCatalogue(ObservedCatalogue):
        def prepare(self, candidate: Choice) -> Data | None:
            raise error

    app = Choice("app", 1)
    catalogue = FaultCatalogue((app,))
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range[int].full()},
        (),
        {},
        preferred_candidate={"app": app}.get,
    )

    with pytest.raises(ResolutionInvariantError) as caught:
        session.solve()

    assert caught.value is error
    assert catalogue.listed == []


def test_original_constraints_and_selected_policy_can_refuse_preferences() -> None:
    first = Choice("app", 1)
    second = Choice("app", 2)
    third = Choice("app", 3)
    catalogue = ObservedCatalogue((first, second, third))
    observed: list[dict[str, Choice]] = []

    def selection_is_admitted(selected: Mapping[str, Choice]) -> bool:
        observed.append(dict(selected))
        return selected["app"] == third

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range[int].full()},
        (),
        {"app": Range[int].singleton(2) | Range[int].singleton(3)},
        preferred_candidate={"app": second}.get,
        selection_policy=selection_is_admitted,
    ).solve()

    assert result.candidates == {"app": third}
    assert {"app": second} in observed
    assert {"app": third} in observed
    assert {"app": first} not in observed


def test_live_metadata_and_eligible_incumbent_precede_unrelated_choices() -> None:
    parent = Choice("parent", 1)
    installed = Choice("app", 1)
    upgrade = Choice("app", 2)
    older = Choice("other", 1)
    newer = Choice("other", 2)
    catalogue = ObservedCatalogue((parent, newer, older, installed, upgrade))
    catalogue.metadata[parent] = Data({"app": Range[int].full()})
    catalogue.metadata[installed] = Data({"other": Range[int].singleton(1)})
    catalogue.metadata[upgrade] = Data({"other": Range[int].singleton(2)})

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"parent": Range[int].full(), "other": Range[int].full()},
        (),
        {},
        preferred_candidate={"app": installed}.get,
    ).solve()

    assert result.candidates == {"parent": parent, "app": installed, "other": older}
    assert upgrade not in catalogue.facts


def test_refreshable_ordinary_session_uses_real_fact_growth() -> None:
    app = Choice("app", 1)
    catalogue = ObservedCatalogue((app,))
    result = CandidateResolution.from_catalogue(
        catalogue, {"app": Range[int].full()}, (), {}, refresh_incomplete=True
    ).solve()
    assert result.candidates == {"app": app}
    assert catalogue.facts[app] == Data({})


@pytest.mark.skipif(
    sys.implementation.name != "cpython", reason="checks reference counting"
)
def test_finished_session_releases_its_catalogue_without_cyclic_gc() -> None:
    app = Choice("app", 1)
    catalogue = Catalogue((app,))
    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range[int].full()}, (), {}, refresh_incomplete=True
    )
    assert session.solve().candidates == {"app": app}
    reference = weakref.ref(catalogue)

    # Pip pauses cyclic collection while retrying with fresh catalogues.
    enabled = gc.isenabled()
    gc.disable()
    try:
        del catalogue, session
        assert reference() is None
    finally:
        if enabled:
            gc.enable()


def test_nonterminal_trial_error_does_not_prove_global_absence() -> None:
    app = Choice("app", 1)

    class RefusingCatalogue(ObservedCatalogue):
        first_read = True

        def prepare(self, candidate: Choice) -> Data | None:
            if self.first_read:
                self.first_read = False
                raise ResolutionError("preferred trial refused")

            return super().prepare(candidate)

    catalogue = RefusingCatalogue((app,))
    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range[int].full()},
        (),
        {},
        preferred_candidate={"app": app}.get,
    ).solve()
    assert result.candidates == {"app": app}
    assert catalogue.listed


def test_selected_graph_requires_actual_prepared_records() -> None:
    app = Choice("app", 1)
    catalogue = ObservedCatalogue((app,))

    class UnpreparedProvider(FileSearchProvider[Choice, Range[int], Pin]):
        def select(self) -> dict[str, Choice]:
            return {"app": app}

    preference = CatalogueAdmission(catalogue, {"app": Range[int].full()}, (), {})
    with pytest.raises(ResolutionInvariantError, match="no prepared metadata"):
        CandidateResolution(UnpreparedProvider(preference)).solve()


@pytest.mark.parametrize("admitted_version", [None, 2])
def test_optional_selection_callback_controls_the_selected_model(
    admitted_version: int | None,
) -> None:
    first = Choice("app", 1)
    second = Choice("app", 2)
    catalogue = ObservedCatalogue((first, second))
    observed: list[Mapping[str, Choice]] = []

    def selection_is_admitted(selected: Mapping[str, Choice]) -> bool:
        observed.append(selected)
        return selected["app"].version == admitted_version

    result = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range[int].full()},
        (),
        {},
        selection_policy=None if admitted_version is None else selection_is_admitted,
    ).solve()

    if admitted_version is None:
        assert result.candidates == {"app": first}
        assert observed == []
    else:
        assert result.candidates == {"app": second}
        assert {"app": first} in observed
        assert {"app": second} in observed


class ObservedFiles(dict[int, Choice]):
    def __init__(self, files: dict[int, Choice]) -> None:
        super().__init__(files)
        self.reads: list[int] = []

    @override
    def __getitem__(self, token: int) -> Choice:
        """Record which decisions need the selected file."""
        self.reads.append(token)
        return super().__getitem__(token)


def test_plan_policy_does_not_read_unreachable_files() -> None:
    app, unused = Choice("app", 1), Choice("unused", 1)
    provider = CandidateResolution.from_catalogue(
        Catalogue((app, unused)),
        {"app": Range.full()},
        (),
        {},
        selection_policy=lambda selected: selected == {"app": app},
    ).provider
    first, other = map(provider.identify, (app, unused))
    provider.receive_decision_scan_hint({}, {"app": first, "unused": other})

    # The decision scan checks every file for yanks. Count only preparation.
    files = ObservedFiles(provider.tokens.files)
    provider.tokens.files = files
    decision = provider.prepare_candidate(FileMetadataKey(first), Range.full())

    assert decision == 0
    assert other not in files.reads


def test_selection_callback_is_cache_only_and_ignores_unreachable_metadata() -> None:
    app = Choice("app", 1)
    dep = Choice("dep", 1)
    other = Choice("other", 1)
    catalogue = ObservedCatalogue((app, dep, other))
    observed: list[Mapping[str, Choice]] = []

    def selection_is_admitted(selected: Mapping[str, Choice]) -> bool:
        observed.append(selected)
        return False

    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range.full()}, (), {}, selection_policy=selection_is_admitted
    )
    provider = session.provider
    app_token, dep_token, other_token = map(provider.identify, (app, dep, other))

    assert session.admits_selection({"app": app}) is True
    assert catalogue.facts == {}
    assert observed == []

    catalogue.facts[app] = Data({"dep": Range[int].full()})
    assert session.admits_selection({"app": app}) is True
    assert session.admits_selection({"app": app, "dep": dep}) is True
    assert catalogue.facts == {app: Data({"dep": Range[int].full()})}
    assert observed == []

    catalogue.facts[dep] = Data({})
    catalogue.facts[other] = Data({})
    provider.receive_decision_scan_hint(
        {}, {"app": app_token, "dep": dep_token, "other": other_token}
    )

    provider.prepare_candidate(FileMetadataKey(other_token), Range.full())

    assert observed == []
    assert session.admits_selection({"app": app, "dep": dep, "other": other}) is False
    assert observed == [{"app": app, "dep": dep}]


def test_preferred_token_view_is_a_consistent_readonly_mapping() -> None:
    app = Choice("app", 1)
    catalogue = ObservedCatalogue((app,))
    preference = CatalogueAdmission(catalogue, {"app": Range[int].full()}, (), {})
    trial = _PreferredProvider(preference, {"app": app}.get, metadata_is_admitted=None)
    assert trial.preferred("app") == app
    assert trial.preferred("missing") is None
    assert trial.choose_version("missing", Range[int].full()) is None
    assert trial.choose_version("app", Range[int].empty()) is None
    token = trial.identify(app)
    view = _PreferredTokens(trial)

    assert dict(view) == {"app": token, FileMetadataKey(token): 0}
    assert len(view) == 2
    with pytest.raises(KeyError):
        view["missing"]
    with pytest.raises(KeyError):
        view[FileMetadataKey(token + 1)]
    with pytest.raises(KeyError):
        view[YankAdmissionKey(token)]
    assert catalogue.listed == []


def test_metadata_priority_is_cache_only_for_wide_and_exact_choices() -> None:
    first = Choice("app", 1)
    second = Choice("app", 2)
    catalogue = ObservedCatalogue((first, second))
    session = CandidateResolution.from_catalogue(
        catalogue, {"app": Range[int].full()}, (), {}
    )
    provider = session.provider
    first_token = provider.identify(first)
    second_token = provider.identify(second)
    choices = Range[int].singleton(first_token) | Range[int].singleton(second_token)
    provider.prioritize("app", choices, {})
    assert catalogue.listed == []
    assert catalogue.facts == {}

    assert provider.choose_version("app", choices) == first_token
    provider.receive_decision_scan_hint(
        {"app": Range[int].singleton(first_token)}, {"app": first_token}
    )
    ordinary = provider.prioritize(
        FileMetadataKey(first_token), Range[int].singleton(0), {}
    )
    assert ordinary < provider.prioritize("app", choices, {})

    assert (
        provider.choose_version("app", Range[int].singleton(first_token)) == first_token
    )
    forced = provider.prioritize(
        FileMetadataKey(first_token), Range[int].singleton(0), {}
    )
    assert forced == ordinary

    assert provider.choose_version("app", choices) == first_token
    assert (
        provider.prioritize(FileMetadataKey(first_token), Range[int].singleton(0), {})
        == ordinary
    )
    assert catalogue.facts == {}


def test_scoped_query_preserves_eligible_preferred_identity_without_listing() -> None:
    first = Choice("app", 1)
    second = Choice("app", 2)
    other = Choice("other", 1)
    alternative = Choice("other", 2)
    catalogue = ObservedCatalogue((first, second, other, alternative))
    session = CandidateResolution.from_catalogue(
        catalogue,
        {"app": Range[int].full()},
        (),
        {},
        preferred_candidate={"app": first}.get,
    )
    provider = session.provider
    app_tokens = [provider.identify(first), provider.identify(second)]
    other_tokens = [provider.identify(other), provider.identify(alternative)]
    query = provider.new_query(AdmissionScope())

    assert query.prioritize(
        "app", Range[int].from_versions(app_tokens), {}
    ) < query.prioritize("other", Range[int].from_versions(other_tokens), {})
    assert catalogue.listed == []
    assert catalogue.facts == {}
