"""Exercise release lookahead and its handoff to precise file selection."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from hypothesis import given
from hypothesis import strategies as st
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_candidates._compat import override
from nab_candidates.admission import IncompleteAdmissionError
from nab_candidates.release_search import PythonFileResolution
from nab_candidates.resolution import CandidateResolution
from nab_candidates.versions import (
    VersionCandidate,
    VersionCandidateCatalogue,
    VersionCandidateMetadata,
)
from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
)
from nab_resolver.ranges import Range


class File(VersionCandidate):
    __slots__ = ("filename",)
    __record_compare_fields__ = ("package", "version", "yanked", "label", "filename")
    __record_init_fields__ = ("package", "version", "yanked", "filename")

    def __init__(
        self,
        package: str,
        version: str | Version,
        filename: str = "wheel",
        *,
        yanked: bool = False,
    ) -> None:
        super().__init__(
            package,
            Version(version) if isinstance(version, str) else version,
            yanked=yanked,
        )
        self.filename = filename


class Wheels(VersionCandidateCatalogue[File, VersionCandidateMetadata]):
    def __init__(self, *files: File) -> None:
        super().__init__(unavailable_reason="wheel metadata is unavailable")
        self.metadata: dict[File, VersionCandidateMetadata | None] = {
            f: VersionCandidateMetadata({}, ()) for f in files
        }
        self.reads: list[File] = []
        self.ordering_inputs = 0

    @override
    def read_choices(self, package: str) -> tuple[File, ...]:
        return tuple(file for file in self.metadata if file.package == package)

    @override
    def read_candidate(self, candidate: File) -> VersionCandidateMetadata | None:
        self.reads.append(candidate)
        return self.metadata[candidate]

    @override
    def order_candidates(
        self, package: str, allowed: VersionRange, choices: Sequence[File]
    ) -> list[File]:
        self.ordering_inputs += len(choices)
        return super().order_candidates(package, allowed, choices)


class ArchiveCatalogue(Wheels):
    @override
    def allows_metadata_lookahead(self, candidate: File) -> bool:
        return candidate.filename != "sdist"


class DirectFileCatalogue(Wheels):
    @override
    def read_choices(self, package: str) -> tuple[File, ...]:
        return tuple(
            file
            for file in super().read_choices(package)
            if file.filename != "direct" or file.package != file.base
        )


@pytest.mark.parametrize("trial", ["preferred", "release", "file"])
def test_base_file_cannot_stand_in_for_extra_metadata(trial: str) -> None:
    class BaseOnly(Wheels):
        @override
        def read_choices(self, package: str) -> tuple[File, ...]:
            return super().read_choices(self.base_name(package))

    base = File("app", "1")
    if trial == "preferred":
        catalogue = Wheels(base, File("app[feature]", "1"))
        preferred = {"app[feature]": base, "app": base}.get
    else:
        catalogue = BaseOnly(base)
        preferred = None

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app[feature]": VersionRange.full()},
        (),
        {},
        preferred_candidate=preferred,
        try_live=trial == "release",
    )

    with pytest.raises(ResolutionInvariantError, match=r"app\[feature\]"):
        session.solve()

    assert not catalogue.reads


@pytest.mark.parametrize("try_live", [False, True])
def test_unlisted_exact_base_satisfies_an_ordinary_root(*, try_live: bool) -> None:
    base = File("app", "1", "direct")
    extra = File("app[x]", "1", "direct")
    listed = File("app", "1")
    catalogue = DirectFileCatalogue(base, extra, listed)
    roots = {"app[x]": VersionRange.full(), "app": VersionRange.full()}

    session = PythonFileResolution.from_catalogue(
        catalogue, roots, (), {}, try_live=try_live
    )

    assert session.solve().candidates == {"app[x]": extra, "app": base}


def test_exact_edges_discover_files_for_empty_root_listings() -> None:
    app = File("app", "1")
    child = File("child", "1", "direct")
    leaf = File("leaf", "1", "direct")
    full = VersionRange.full()
    catalogue = DirectFileCatalogue(app, child, leaf)
    catalogue.metadata[app] = VersionCandidateMetadata({"child": full}, ())
    catalogue.metadata[child] = VersionCandidateMetadata({"leaf": full}, ())
    exact = {app: (child,), child: (leaf,)}

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"leaf": full, "child": full, "app": full},
        (),
        {},
        exact_dependencies=lambda file: exact.get(file, ()),
    )

    assert session.solve().candidates == {"app": app, "child": child, "leaf": leaf}
    assert catalogue.reads == [app, child, leaf]


def test_backtracking_cannot_keep_a_discarded_parents_unlisted_file() -> None:
    newer = File("app", "2")
    older = File("app", "1")
    direct = File("lib", "1", "direct")
    full = VersionRange.full()
    catalogue = DirectFileCatalogue(newer, older, direct)
    catalogue.metadata[newer] = VersionCandidateMetadata({"lib": full}, ())

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app": full, "lib": full},
        (),
        {},
        exact_dependencies=lambda file: (direct,) if file == newer else (),
        selection_policy=lambda selected: selected["app"] == older,
    )

    with pytest.raises(ResolutionError) as caught:
        session.solve()

    assert caught.value.incompatibility is not None
    assert direct in catalogue.reads


def test_unlisted_file_can_satisfy_two_disjoint_listing_domains() -> None:
    checker = File("checker", "1")
    app = File("app", "1")
    older = File("lib", "1")
    newer = File("lib", "3")
    direct = File("lib", "2", "direct")
    full = VersionRange.full()
    catalogue = DirectFileCatalogue(checker, app, older, newer, direct)
    catalogue.metadata[checker] = VersionCandidateMetadata(
        {"lib": Requirement("lib<=2").specifier.to_range()}, ()
    )
    catalogue.metadata[app] = VersionCandidateMetadata({"lib": full}, ())

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {
            "checker": full,
            "lib": Requirement("lib>=2").specifier.to_range(),
            "app": full,
        },
        (),
        {},
        exact_dependencies=lambda file: (direct,) if file == app else (),
    )

    assert session.solve().candidates == {"checker": checker, "app": app, "lib": direct}


@pytest.mark.parametrize("try_live", [False, True])
@pytest.mark.parametrize("implicit", [False, True])
def test_failed_index_file_can_be_replaced_by_an_unlisted_exact_file(
    *, try_live: bool, implicit: bool
) -> None:
    stale = File("lib", "1", "wheel")
    direct = File("lib", "2", "direct")
    name = "lib[x]" if implicit else "app"
    preferred = File(name, "2", "direct" if implicit else "wheel")
    alternate = File(name, "1")
    catalogue = DirectFileCatalogue(stale, direct, preferred, alternate)
    catalogue.metadata[stale] = None
    full = VersionRange.full()

    if implicit:
        exact = None
    else:
        catalogue.metadata[preferred] = VersionCandidateMetadata({"lib": full}, ())
        catalogue.metadata[alternate] = catalogue.metadata[preferred]

        def exact(candidate: File) -> tuple[File, ...]:
            return (direct,) if candidate.package == name else ()

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"lib": full, name: full},
        (),
        {},
        exact_dependencies=exact,
        extend_exact_listings=None if implicit else True,
        try_live=try_live,
    )

    assert session.solve().candidates == {"lib": direct, name: preferred}
    assert set(catalogue.reads) == {stale, preferred, direct}


@pytest.mark.parametrize("prepared", [False, True])
@pytest.mark.parametrize("missing_listing", [False, True])
def test_source_search_can_reach_a_listing_outside_the_query(
    *, prepared: bool, missing_listing: bool
) -> None:
    stale = File("lib", "1")
    direct = File("lib", "2", "direct")
    preferred, alternate = File("app", "2"), File("app", "1")
    bridge = File("bridge", "1")
    full = VersionRange.full()
    catalogue = DirectFileCatalogue(stale, direct, preferred, alternate, bridge)
    catalogue.metadata[stale] = None
    if missing_listing:
        catalogue.missing_listings.add("lib")

    app_data = VersionCandidateMetadata({"bridge": full}, ())
    for app in (preferred, alternate):
        catalogue.metadata[app] = app_data
        catalogue.prepare(app)

    catalogue.metadata[bridge] = VersionCandidateMetadata({"lib": full}, ())
    if prepared:
        catalogue.choices("bridge")
        catalogue.prepare(bridge)

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"lib": full, "app": full},
        (),
        {},
        extend_exact_listings=None if prepared else True,
        exact_dependencies=lambda file: (direct,) if file == bridge else (),
    )

    assert session.solve().candidates == {
        "lib": direct,
        "bridge": bridge,
        "app": preferred,
    }
    assert set(catalogue.reads) == {preferred, alternate, stale, bridge, direct}
    assert len(catalogue.reads) == 5


@pytest.mark.parametrize("try_live", [False, True])
@pytest.mark.parametrize("with_dependencies", [False, True])
def test_missing_root_does_not_combine_independent_release_choices(
    *, try_live: bool, with_dependencies: bool
) -> None:
    names = tuple(f"independent-{index}" for index in range(8))
    files = [File(name, version) for name in names for version in ("1", "2")]
    full = VersionRange.full()
    common = File("common", "1")
    outside_bounds = tuple(File(name, "3") for name in names)
    catalogue = Wheels(*files, *outside_bounds, common)
    roots = dict.fromkeys((*names, "missing"), full)
    constraints = dict.fromkeys(names, Requirement("app<3").specifier.to_range())
    if with_dependencies:
        for file in files:
            catalogue.metadata[file] = VersionCandidateMetadata({"common": full}, ())
        catalogue.metadata[files[0]] = None
        # A closed cycle cannot introduce the missing package either.
        catalogue.metadata[common] = VersionCandidateMetadata({names[0]: full}, ())
        files.append(common)

    session = PythonFileResolution.from_catalogue(
        catalogue, roots, (), constraints, try_live=try_live, max_rounds=512
    )
    with pytest.raises(ResolutionError, match="missing") as caught:
        session.solve()

    assert caught.value.incompatibility is not None
    assert set(catalogue.reads) == set(files)


def test_literal_extra_bound_can_discover_its_direct_base_file() -> None:
    extra = File("lib[x]", "1", "direct")
    base = File("lib", "1", "direct")
    index = File("lib", "1.0")
    catalogue = DirectFileCatalogue(extra, base, index)
    catalogue.metadata[index] = VersionCandidateMetadata(
        {"lib[x]": Requirement("lib===1.0").specifier.to_range()}, ()
    )

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"lib[x]": Requirement("lib===1").specifier.to_range()},
        (),
        {},
        try_live=True,
        max_rounds=32,
    )

    assert session.solve().candidates == {"lib[x]": extra, "lib": base}


@pytest.mark.parametrize(
    ("alternating", "use_constraints"), [(False, False), (True, False), (True, True)]
)
def test_repeated_source_conflicts_do_not_rescan_the_release_listing(
    *, alternating: bool, use_constraints: bool
) -> None:
    sources = [File("app", str(version), "sdist") for version in range(32)]
    runtimes = [File("runtime-a", "1")]
    if alternating:
        runtimes.append(File("runtime-b", "1"))
    catalogue = ArchiveCatalogue(*sources, *runtimes)

    for index, file in enumerate(sources[1:]):
        name = runtimes[index % len(runtimes)].package
        conflict = Requirement(f"{name}>=2").specifier.to_range()
        catalogue.metadata[file] = VersionCandidateMetadata({name: conflict}, ())

    full = VersionRange.full()
    pins = {
        runtime.package: VersionRange.singleton(runtime.version) for runtime in runtimes
    }
    roots = {"app": full, **(dict.fromkeys(pins, full) if use_constraints else pins)}
    session = PythonFileResolution.from_catalogue(
        catalogue, roots, (), pins if use_constraints else {}, try_live=True
    )

    assert session.solve().candidates == {
        "app": sources[0],
        **{runtime.package: runtime for runtime in runtimes},
    }
    assert len(catalogue.reads) == len(sources) + len(runtimes)
    assert set(catalogue.reads) == {*sources, *runtimes}
    assert catalogue.ordering_inputs <= 4 * len(sources)


def test_source_conflicts_keep_release_search_with_a_small_budget() -> None:
    sources = [File("app", str(version), "sdist") for version in range(16)]
    runtime = File("runtime", "1")
    catalogue = ArchiveCatalogue(*sources, runtime)
    rejected = VersionCandidateMetadata(
        {"runtime": Requirement("runtime>=2").specifier.to_range()}, ()
    )
    catalogue.metadata.update(dict.fromkeys(sources[1:], rejected))

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {
            "app": VersionRange.full(),
            "runtime": VersionRange.singleton(runtime.version),
        },
        (),
        {},
        try_live=True,
        max_rounds=60,
    )

    assert session.solve().candidates == {"app": sources[0], "runtime": runtime}


def test_reconsidering_a_source_keeps_selected_extra_metadata() -> None:
    feature = File("feature", "1")
    extra = File("feature[x]", "1")
    runtime = File("runtime", "1")
    runtime_latest = File("runtime", "2")
    newer = File("app", "2", "sdist")
    older = File("app", "1", "sdist")
    catalogue = ArchiveCatalogue(feature, extra, runtime, runtime_latest, newer, older)
    catalogue.metadata.update(
        dict.fromkeys(
            (newer, older),
            VersionCandidateMetadata(
                {"runtime": VersionRange.singleton(runtime.version)}, ()
            ),
        )
    )
    full = VersionRange.full()
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {
            "feature[x]": full,
            "runtime": full,
            "app": full,
        },
        (),
        {},
        try_live=True,
    )

    assert session.solve().candidates == {
        "feature": feature,
        "feature[x]": extra,
        "runtime": runtime,
        "app": newer,
    }
    assert catalogue.reads.index(extra) < catalogue.reads.index(newer)


@pytest.mark.parametrize("max_rounds", [60, 1_000])
def test_wide_listing_with_an_absent_dependency_finds_an_older_release(
    max_rounds: int,
) -> None:
    files = [File("app", str(version)) for version in range(16)]
    catalogue = Wheels(*files)
    full = VersionRange.full()
    rejected = VersionCandidateMetadata({"absent": full}, ())
    catalogue.metadata.update(dict.fromkeys(files[1:], rejected))
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app": full},
        (),
        {},
        extend_exact_listings=False,
        refresh_incomplete=True,
        try_live=True,
        max_rounds=max_rounds,
    )

    assert session.solve().candidates == {"app": files[0]}
    assert set(catalogue.reads) == set(files)
    if max_rounds == 1_000:
        assert catalogue.ordering_inputs <= 4 * len(files)


@pytest.mark.parametrize("try_live", [False, True])
@pytest.mark.parametrize("prepared", [False, True])
def test_discovery_checks_live_exact_alternatives_to_a_yanked_file(
    *, try_live: bool, prepared: bool
) -> None:
    newer, older = File("app", "2"), File("app", "1")
    yanked = File("lib", "1", yanked=True)
    live = File("lib", "1", "direct")
    catalogue = DirectFileCatalogue(newer, older, yanked, live)
    full = VersionRange.full()
    catalogue.metadata[older] = VersionCandidateMetadata({"lib": full}, ())
    if prepared:
        catalogue.prepare(older)
    pin = Requirement("lib==1")

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"lib": pin.specifier.to_range(), "app": full},
        (pin,),
        {},
        exact_dependencies=lambda choice: (live,) if choice == older else (),
        extend_exact_listings=None if prepared else True,
        try_live=try_live,
    )

    assert session.solve().candidates == {"app": older, "lib": live}
    assert yanked not in catalogue.reads


@pytest.mark.parametrize("try_live", [False, True])
def test_discovery_checks_prepared_base_of_an_unread_extra(try_live: bool) -> None:
    newer, older = File("app", "2"), File("app", "1")
    new_extra, old_extra = File("app[x]", "2"), File("app[x]", "1")
    yanked = File("lib", "1", yanked=True)
    live = File("lib", "1", "direct")
    catalogue = DirectFileCatalogue(newer, older, new_extra, old_extra, yanked, live)
    full = VersionRange.full()
    catalogue.metadata[older] = VersionCandidateMetadata({"lib": full}, ())
    catalogue.prepare(older)
    pin = Requirement("lib==1")

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"lib": pin.specifier.to_range(), "app[x]": full},
        (pin,),
        {},
        exact_dependencies=lambda choice: (live,) if choice == older else (),
        try_live=try_live,
    )

    assert session.solve().candidates == {
        "app[x]": old_extra,
        "app": older,
        "lib": live,
    }
    assert yanked not in catalogue.reads


def test_listed_file_domains_keep_yank_proofs_within_budget() -> None:
    base = File("a", "1", yanked=True)
    archive = File("a", "1", "sdist", yanked=True)
    rejected = File("a", "1.0")
    extras = tuple(
        File("a[x]", file.label, file.filename, yanked=file.yanked)
        for file in (base, archive, rejected)
    )
    live = File("b", "1")
    yanked = File("b", "1", "sdist", yanked=True)
    alias = File("b", "1.0", yanked=True)
    root = File("c", "1")
    full = VersionRange.full()
    one = VersionRange.singleton(Version("1"))
    catalogue = ArchiveCatalogue(
        base, archive, rejected, *extras, live, yanked, alias, root
    )
    catalogue.metadata.update(dict.fromkeys((rejected, *extras[:2], live)))
    catalogue.metadata[root] = VersionCandidateMetadata({"a[x]": full, "c": full}, ())
    catalogue.metadata[alias] = VersionCandidateMetadata({"a": full}, ())

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"c": full, "a": one, "b": full},
        (Requirement("a==1"), Requirement("b==1")),
        {"b": one},
        max_rounds=500,
    )

    with pytest.raises(ResolutionError) as caught:
        session.solve()

    assert caught.value.incompatibility is not None


def test_missing_preferred_dependency_falls_back_to_the_listing() -> None:
    app = File("app", "1")
    yanked = File("lib", "2", yanked=True)
    live = File("lib", "1")
    full = VersionRange.full()
    catalogue = Wheels(app, yanked, live)
    catalogue.metadata[app] = VersionCandidateMetadata({"lib": full}, ())

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app": full},
        (),
        {},
        preferred_candidate={"app": app, "lib": yanked}.get,
    )

    assert session.solve().candidates == {"app": app, "lib": live}


def test_one_live_release_needs_no_separate_metadata_decision() -> None:
    wheel = File("lib", "1")
    catalogue = Wheels(wheel)
    session = PythonFileResolution.from_catalogue(
        catalogue, {"lib": VersionRange.full()}, (), {}, try_live=True, max_rounds=2
    )

    assert session.solve().candidates == {"lib": wheel}
    assert catalogue.reads == [wheel]


def test_another_wheel_can_supply_metadata_at_the_same_release() -> None:
    broken, usable = File("lib", "1", "broken"), File("lib", "1", "usable")
    catalogue = Wheels(broken, usable)
    catalogue.metadata[broken] = None
    session = PythonFileResolution.from_catalogue(
        catalogue, {"lib": VersionRange.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"lib": usable}
    assert catalogue.reads == [broken, usable]


def test_rejected_files_leave_older_releases_in_the_release_search() -> None:
    newest, older, usable = (File("lib", version) for version in ("3", "2", "1"))
    catalogue = Wheels(newest, older, usable)
    catalogue.metadata[newest] = catalogue.metadata[older] = None
    session = PythonFileResolution.from_catalogue(
        catalogue, {"lib": VersionRange.full()}, (), {}, try_live=True, max_rounds=2
    )

    assert session.solve().candidates == {"lib": usable}
    assert catalogue.reads == [newest, older, usable]


def test_release_search_can_revisit_an_equal_version_with_a_different_label() -> None:
    short, long = File("lib", "1"), File("lib", "1.0")
    applications = [File("app", version) for version in ("2", "1")]
    catalogue = Wheels(short, long, *applications)
    required = Requirement("lib===1.0")
    for app in applications:
        catalogue.metadata[app] = VersionCandidateMetadata(
            {"lib": required.specifier.to_range()}, (required,)
        )
    roots = dict.fromkeys(("lib", "app"), VersionRange.full())

    result = PythonFileResolution.from_catalogue(
        catalogue, roots, (), {}, try_live=True, max_rounds=100
    ).solve()

    assert result.candidates["lib"] == long


def test_extra_requires_the_selected_dependency_to_match_its_literal_label() -> None:
    lib, base, extra = File("lib", "1"), File("app", "2"), File("app[x]", "2")
    catalogue = Wheels(lib, base, extra)
    required = Requirement("lib===1.0")
    catalogue.metadata[extra] = VersionCandidateMetadata(
        {"lib": required.specifier.to_range()}, (required,)
    )
    roots = dict.fromkeys(("lib", "app[x]"), VersionRange.full())

    with pytest.raises(ResolutionError) as caught:
        PythonFileResolution.from_catalogue(
            catalogue, roots, (), {}, try_live=True
        ).solve()

    assert caught.value.incompatibility is not None


class FinalReleases(Wheels):
    @override
    def candidate_prereleases(self, package: str) -> bool:
        return False


@pytest.mark.parametrize("reject_metadata", [False, True])
def test_preferred_and_exact_prereleases_follow_file_policy(
    *, reject_metadata: bool
) -> None:
    stable, preview = File("lib", "1"), File("lib", "2rc1")
    app = File("app", "1")
    catalogue = FinalReleases(app, stable, preview)
    if reject_metadata:
        catalogue.metadata[preview] = None
    full = VersionRange.full()
    catalogue.metadata[app] = VersionCandidateMetadata({"lib": full}, ())

    assert tuple(catalogue.ordered("lib", full)) == (stable,)

    preferred = PythonFileResolution.from_catalogue(
        catalogue,
        {"lib": full},
        (),
        {},
        preferred_candidate={"lib": preview}.get,
        try_live=True,
    ).solve()

    assert preferred.candidates["lib"] == (stable if reject_metadata else preview)

    exact = PythonFileResolution.from_catalogue(
        catalogue,
        {"app": full},
        (),
        {},
        exact_dependencies=lambda candidate: (preview,) if candidate == app else (),
        try_live=True,
    )
    if reject_metadata:
        with pytest.raises(ResolutionError) as caught:
            exact.solve()
        assert caught.value.incompatibility is not None
    else:
        assert exact.solve().candidates["lib"] == preview


def test_extra_metadata_waits_for_its_exact_base_wheel() -> None:
    extra, base, library = File("app[x]", "1"), File("app", "1"), File("lib", "2")
    newer = File("lib", "3")
    catalogue = Wheels(extra, base, library, newer)
    catalogue.metadata[extra] = VersionCandidateMetadata(
        {"lib": VersionRange.full()}, ()
    )
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app[x]": VersionRange.full()},
        (),
        {"lib": VersionRange.singleton(library.version)},
        try_live=True,
    )
    result = session.solve()

    assert result.candidates == {"app[x]": extra, "app": base, "lib": library}
    assert set(result.edges) == {("app[x]", "app"), ("app[x]", "lib")}
    assert newer not in catalogue.reads
    assert catalogue.reads.index(base) < catalogue.reads.index(extra)


def test_incompatible_base_does_not_read_the_extra_wheel() -> None:
    extra, base = File("app[x]", "1"), File("app", "2")
    catalogue = Wheels(extra, base)
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app[x]": VersionRange.full(), "app": VersionRange.singleton(base.version)},
        (),
        {},
        try_live=True,
    )

    with pytest.raises(ResolutionError):
        session.solve()

    assert extra not in catalogue.reads


def test_equal_base_and_extra_bounds_finish_in_one_query() -> None:
    base, extra = File("app", "1"), File("app[x]", "1")
    host = Wheels(base, extra)
    allowed = VersionRange.singleton(base.version)
    session = PythonFileResolution.from_catalogue(
        host, {"app": allowed, "app[x]": allowed}, (), {}, try_live=True, max_rounds=4
    )

    assert session.solve().candidates == {"app": base, "app[x]": extra}
    assert host.reads == [base, extra]


def test_rejected_extra_metadata_tries_another_release() -> None:
    newer, older = File("app", "2"), File("app", "1")
    rejected, usable = File("app[x]", "2"), File("app[x]", "1")
    host = Wheels(newer, older, rejected, usable)
    host.metadata[rejected] = None
    session = PythonFileResolution.from_catalogue(
        host, {"app[x]": VersionRange.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"app": older, "app[x]": usable}
    assert rejected in host.reads


@pytest.mark.parametrize(
    ("pinned", "broken_live_sibling"), [(True, False), (True, True), (False, True)]
)
def test_parent_pin_can_keep_a_release_with_a_withdrawn_file(
    *, pinned: bool, broken_live_sibling: bool
) -> None:
    newer, older = File("app", "2"), File("app", "1")
    yanked, live = File("lib", "2", yanked=True), File("lib", "1")
    requirement = Requirement("lib==2" if pinned else "lib>=2")
    host = Wheels(newer, older, yanked, live)
    if broken_live_sibling:
        host.metadata[File("lib", "2")] = VersionCandidateMetadata(
            {"missing": VersionRange.full()}, ()
        )
    host.metadata[newer] = VersionCandidateMetadata(
        {"lib": requirement.specifier.to_range()}, (requirement,) if pinned else ()
    )
    host.metadata[older] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(live.version)}, ()
    )
    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}, try_live=True
    )

    model = session.solve()

    if pinned:
        assert model.candidates == {"app": newer, "lib": yanked}
        assert model.admission_sources == {"lib": ("app==2 requires lib==2",)}
    else:
        assert model.candidates == {"app": older, "lib": live}
        assert yanked not in host.reads


def test_unavailable_file_with_no_alternative_is_incomplete() -> None:
    missing = File("lib", "1")
    host = Wheels(missing)
    host.unavailable.add(missing)

    with pytest.raises(IncompleteAdmissionError):
        PythonFileResolution.from_catalogue(
            host, {"lib": VersionRange.full()}, (), {}, try_live=True
        ).solve()


def test_release_and_file_queries_share_the_round_budget() -> None:
    app = File("app", "1")
    lib = File("lib", "1")
    host = Wheels(app, lib)
    host.metadata[app] = VersionCandidateMetadata({"lib": VersionRange.full()}, ())
    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}, try_live=True, max_rounds=1
    )

    with pytest.raises(ResolutionLimitError):
        session.solve()

    assert session.remaining_rounds == 0


@pytest.mark.parametrize("older_file", ["wheel", "sdist"])
def test_backtracking_can_use_a_different_wheel_at_the_preferred_release(
    older_file: str,
) -> None:
    wheel = File("app", "2", "first")
    alternate = File("app", "2", "second")
    older = File("app", "1", older_file)
    plugin = File("plugin", "1")
    host = ArchiveCatalogue(wheel, alternate, older, plugin)
    host.metadata[wheel] = VersionCandidateMetadata({"plugin": VersionRange.full()}, ())
    host.metadata[plugin] = VersionCandidateMetadata(
        {"missing": VersionRange.full()}, ()
    )
    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}, try_live=True
    )

    result = session.solve()

    assert result.candidates == {"app": alternate}
    if older_file == "sdist":
        assert older not in host.reads


def test_sibling_check_preserves_a_small_release_budget() -> None:
    installed = File("plugin", "2", "installed")
    wheel = File("plugin", "2")
    older = File("plugin", "1", "sdist")
    client = File("client", "2")
    fallback = File("client", "1", "sdist")
    high, low = File("lib", "2"), File("lib", "1")
    host = ArchiveCatalogue(client, fallback, installed, wheel, older, high, low)
    for file, library in ((client, high), (installed, low), (older, low)):
        host.metadata[file] = VersionCandidateMetadata(
            {"lib": VersionRange.singleton(library.version)}, ()
        )

    # The release search can finish in 14 rounds, including the final
    # completion check. Starting another search would use up that budget.
    session = PythonFileResolution.from_catalogue(
        host,
        dict.fromkeys(("plugin", "client"), VersionRange.full()),
        (),
        {},
        try_live=True,
        extend_exact_listings=False,
        max_rounds=14,
    )

    result = session.solve()

    assert result.candidates == {"plugin": installed, "client": fallback, "lib": low}


def test_root_pin_can_require_a_withdrawn_file() -> None:
    wheel = File("lib", "1", yanked=True)
    pin = Requirement("lib==1")
    result = PythonFileResolution.from_catalogue(
        Wheels(wheel), {"lib": pin.specifier.to_range()}, (pin,), {}, try_live=True
    ).solve()

    assert result.candidates == {"lib": wheel}
    assert result.admission_sources["lib"]


def test_pin_found_during_lookahead_can_reopen_a_skipped_yanked_release() -> None:
    plugin, older_plugin = File("plugin", "2"), File("plugin", "1")
    newest, pinned, oldest = (File("grant", version) for version in ("3", "2", "1"))
    live, yanked, broken = (
        File("lib", "3"),
        File("lib", "2", yanked=True),
        File("lib", "1"),
    )
    host = Wheels(plugin, older_plugin, newest, pinned, oldest, live, yanked, broken)
    bound = Requirement("lib<3").specifier.to_range()
    host.metadata[plugin] = VersionCandidateMetadata({"lib": bound}, ())
    host.metadata[newest] = VersionCandidateMetadata({"lib": bound}, ())
    host.metadata[broken] = VersionCandidateMetadata(
        {"missing": VersionRange.full()}, ()
    )
    pin = Requirement("lib==2")
    host.metadata[pinned] = VersionCandidateMetadata(
        {"lib": pin.specifier.to_range()}, (pin,)
    )
    roots = dict.fromkeys(("plugin", "grant"), VersionRange.full())

    model = PythonFileResolution.from_catalogue(
        host, roots, (), {}, try_live=True
    ).solve()

    assert model.candidates == {"plugin": plugin, "grant": pinned, "lib": yanked}
    assert model.admission_sources == {"lib": ("grant==2 requires lib==2",)}


def test_unpinned_yank_is_skipped_before_reading_metadata() -> None:
    old = File("lib", "1", yanked=True)
    host = Wheels(old)
    with pytest.raises(ResolutionError):
        PythonFileResolution.from_catalogue(
            host, {"lib": VersionRange.full()}, (), {}, try_live=True
        ).solve()

    assert not host.reads


def test_empty_requirements_use_one_query() -> None:
    session = PythonFileResolution.from_catalogue(
        Wheels(), {}, (), {}, try_live=True, max_rounds=1
    )

    assert session.solve().candidates == {}
    assert session.remaining_rounds == 0


def test_whole_plan_may_refuse_the_first_file() -> None:
    newer, older = File("lib", "2"), File("lib", "1")
    seen: list[File] = []
    result = PythonFileResolution.from_catalogue(
        Wheels(newer, older),
        {"lib": VersionRange.full()},
        (),
        {},
        selection_policy=lambda selected: selected["lib"] == older,
        on_candidate_considered=seen.append,
        try_live=True,
    ).solve()

    assert result.candidates == {"lib": older}
    assert list(dict.fromkeys(seen)) == [newer, older]


def test_exact_dependency_uses_the_required_file_before_index_metadata() -> None:
    app = File("app", "1")
    index, source = File("lib", "1", "index"), File("lib", "1", "source")
    host = Wheels(app, index, source)
    host.metadata[app] = VersionCandidateMetadata({"lib": VersionRange.full()}, ())
    result = PythonFileResolution.from_catalogue(
        host,
        {"app": VersionRange.full()},
        (),
        {},
        exact_dependencies=lambda choice: (source,) if choice is app else (),
        try_live=True,
    ).solve()

    assert result.candidates == {"app": app, "lib": source}
    assert index not in host.reads


def test_exact_file_requires_a_matching_dependency_declaration() -> None:
    app, child = File("app", "1"), File("lib", "2")
    session = PythonFileResolution.from_catalogue(
        Wheels(app, child),
        {"app": VersionRange.full()},
        (),
        {},
        exact_dependencies=lambda choice: (child,) if choice is app else (),
        try_live=True,
    )

    with pytest.raises(ResolutionInvariantError, match="no prepared dependency edge"):
        session.solve()


def test_extra_can_bind_its_selected_base_file() -> None:
    base, extra = File("app", "1"), File("app[x]", "1")
    host = Wheels(base, extra)
    host.metadata[extra] = VersionCandidateMetadata({"app": VersionRange.full()}, ())
    session = PythonFileResolution.from_catalogue(
        host,
        {"app[x]": VersionRange.full()},
        (),
        {},
        exact_dependencies=lambda choice: (base,) if choice == extra else (),
        try_live=True,
    )

    assert session.solve().candidates == {"app[x]": extra, "app": base}
    assert host.reads == [base, extra]


@pytest.mark.parametrize(
    ("with_callback", "extend_exact_listings"),
    [(False, True), (True, True), (True, False)],
)
def test_extra_alone_supplies_its_exact_base_file(
    *, with_callback: bool, extend_exact_listings: bool
) -> None:
    class DirectExtraCatalogue(Wheels):
        @override
        def read_choices(self, package: str) -> tuple[File, ...]:
            if package == "app":
                return ()

            return super().read_choices(package)

    base, extra = File("app", "2"), File("app[x]", "2")
    host = DirectExtraCatalogue(base, extra)
    session = PythonFileResolution.from_catalogue(
        host,
        {"app[x]": VersionRange.full()},
        (),
        {},
        exact_dependencies=(lambda _: ()) if with_callback else None,
        extend_exact_listings=extend_exact_listings,
    )

    assert session.solve().candidates == {"app[x]": extra, "app": base}


@pytest.mark.parametrize("with_callback", [False, True])
@pytest.mark.parametrize("try_live", [False, True])
def test_yanked_extra_supplies_its_exact_base_during_admission(
    with_callback: bool, *, try_live: bool
) -> None:
    base = File("app", "1", "direct", yanked=True)
    extra = File("app[x]", "1", "direct", yanked=True)
    live = File("app", "1", "index")

    class DirectExtraCatalogue(Wheels):
        @override
        def read_choices(self, package: str) -> tuple[File, ...]:
            return tuple(file for file in super().read_choices(package) if file != base)

    catalogue = DirectExtraCatalogue(base, extra, live)
    pin = Requirement("app[x]==1")
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app[x]": pin.specifier.to_range()},
        (pin,),
        {},
        exact_dependencies=(lambda _: ()) if with_callback else None,
        try_live=try_live,
    )

    selection = session.solve()

    assert selection.candidates == {"app[x]": extra, "app": base}
    assert selection.admission_sources == {"app": ("input pin app[x]==1",)}


@pytest.mark.parametrize(("rounds", "prepared"), [(2, 1), (5, 2)])
def test_release_lookahead_defers_unread_archives_until_each_decision(
    rounds: int, prepared: int
) -> None:
    runtime = File("runtime", "1")
    archives = [File("app", str(version), "sdist") for version in (3, 2, 1)]
    host = ArchiveCatalogue(runtime, *archives)
    for archive in archives:
        host.metadata[archive] = VersionCandidateMetadata(
            {"runtime": VersionRange.singleton(Version("2"))}, ()
        )
    session = PythonFileResolution.from_catalogue(
        host,
        {
            "runtime": VersionRange.singleton(runtime.version),
            "app": VersionRange.full(),
        },
        (),
        {},
        try_live=True,
        max_rounds=rounds,
    )

    with pytest.raises(ResolutionLimitError):
        session.solve()

    prepared_archives = [choice for choice in host.reads if choice in archives]
    assert prepared_archives == archives[:prepared]


def test_file_order_restores_an_excluded_prefix_when_the_domain_widens() -> None:
    first, second, third = (File("app", version) for version in ("3", "2", "1"))
    host = Wheels(first, second, third)
    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}
    )
    provider = session.provider
    allowed = provider.encode_range("app", VersionRange.full())
    first_token = provider.identify(first)
    second_token = provider.identify(second)

    narrowed = allowed - Range.singleton(first_token)
    assert provider.candidate_token("app", narrowed) == second_token
    assert provider.candidate_token("app", Range.empty()) is None
    assert provider.candidate_token("app", allowed) == first_token


@pytest.mark.property
@given(
    registration_order=st.permutations(tuple(range(1, 9))),
    domains=st.lists(st.sets(st.integers(1, 8)), min_size=2, max_size=8),
)
def test_file_order_respects_each_new_token_domain(
    registration_order: list[int], domains: list[set[int]]
) -> None:
    files = {version: File("app", str(version)) for version in registration_order}
    session = PythonFileResolution.from_catalogue(
        Wheels(*files.values()), {"app": VersionRange.full()}, (), {}
    )
    provider = session.provider
    # File identities can be registered before the catalogue supplies release order.
    tokens = {version: provider.identify(file) for version, file in files.items()}

    for domain in domains:
        allowed = Range.from_versions(tokens[version] for version in domain)
        expected = tokens[max(domain)] if domain else None

        assert provider.candidate_token("app", allowed) == expected


def test_fallback_ranks_prereleases_using_the_selected_dependency() -> None:
    bad, good = File("app", "1", "bad"), File("app", "1", "good")
    stable, prerelease = File("runtime", "2"), File("runtime", "3rc1")
    host = Wheels(bad, good, stable, prerelease)
    host.metadata[bad] = VersionCandidateMetadata({"missing": VersionRange.full()}, ())
    host.metadata[good] = VersionCandidateMetadata(
        {"runtime": Requirement("runtime>=2rc1").specifier.to_range()}, ()
    )
    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"app": good, "runtime": prerelease}


def test_discarded_parent_cannot_change_prerelease_order() -> None:
    first, second = File("app", "2"), File("app", "1")
    stable, prerelease = File("runtime", "2"), File("runtime", "3rc1")
    host = Wheels(first, second, stable, prerelease)
    host.metadata[first] = VersionCandidateMetadata(
        {
            "runtime": Requirement("runtime>=2rc1").specifier.to_range(),
            "missing": VersionRange.full(),
        },
        (),
    )
    host.metadata[second] = VersionCandidateMetadata(
        {"runtime": Requirement("runtime>=2").specifier.to_range()}, ()
    )
    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}
    )

    assert session.solve().candidates == {"app": second, "runtime": stable}


def test_root_bound_skips_incompatible_release_files() -> None:
    newer, older = File("app", "2"), File("app", "1")
    rejected = File("app", "2", "rejected")
    renderer = File("renderer", "1")
    host = Wheels(newer, rejected, older, renderer)
    host.facts[rejected] = None
    host.metadata[newer] = VersionCandidateMetadata(
        {"renderer": VersionRange.singleton(Version("2"))}, ()
    )
    session = PythonFileResolution.from_catalogue(
        host,
        {
            "app": VersionRange.full(),
            "renderer": VersionRange.singleton(renderer.version),
        },
        (),
        {},
        try_live=True,
    )

    assert session.solve().candidates == {"app": older, "renderer": renderer}
    assert rejected not in host.reads


@pytest.mark.parametrize("root_rejection", [None, "13", "11.5"])
def test_repeated_dependency_conflict_reconsiders_the_selected_release(
    root_rejection: str | None,
) -> None:
    preferred, compatible = File("runtime", "2"), File("runtime", "1")
    plugins = [File("plugin", str(version)) for version in range(1, 13)]
    catalogue = Wheels(preferred, compatible, *plugins)
    for plugin in plugins:
        catalogue.metadata[plugin] = VersionCandidateMetadata(
            {"runtime": VersionRange.singleton(compatible.version)}, ()
        )
    runtime_range = VersionRange.full()
    expected = set(plugins[-4:])
    if root_rejection is not None:
        impossible = File("plugin", root_rejection)
        catalogue.metadata[impossible] = VersionCandidateMetadata(
            {"runtime": VersionRange.singleton(Version("3"))}, ()
        )
        runtime_range = Requirement("runtime<=2").specifier.to_range()
        expected.add(impossible)

    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"runtime": runtime_range, "plugin": VersionRange.full()},
        (),
        {},
        try_live=True,
    )

    assert session.solve().candidates == {"runtime": compatible, "plugin": plugins[-1]}
    assert {file for file in catalogue.reads if file.package == "plugin"} == expected


@pytest.mark.parametrize("context", ["reconsider", "prepared", "root", "constraint"])
def test_release_scan_reconsiders_a_parent_when_it_can_avoid_building_an_archive(
    context: str,
) -> None:
    newer, older = File("runtime", "2"), File("runtime", "1")
    library = [File("lib", str(version)) for version in (1, 2, 3)]
    plugin, archive = File("plugin", "2"), File("plugin", "1", "sdist")
    catalogue = ArchiveCatalogue(newer, older, *library, plugin, archive)
    catalogue.metadata[newer] = VersionCandidateMetadata(
        {"lib": Requirement("lib>=2").specifier.to_range()}, ()
    )
    catalogue.metadata[plugin] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(library[0].version)}, ()
    )
    required = VersionRange.singleton(library[1].version)
    catalogue.metadata[archive] = VersionCandidateMetadata({"lib": required}, ())
    roots = dict.fromkeys(("runtime", "plugin"), VersionRange.full())
    constraints = {}
    if context == "prepared":
        catalogue.prepare(archive)
        catalogue.reads.clear()
    elif context == "root":
        roots["lib"] = required
    elif context == "constraint":
        constraints["lib"] = required

    result = PythonFileResolution.from_catalogue(
        catalogue, roots, (), constraints, try_live=True
    ).solve()

    if context == "reconsider":
        assert result.candidates == {
            "runtime": older,
            "plugin": plugin,
            "lib": library[0],
        }
        assert archive not in catalogue.reads
    else:
        assert result.candidates == {
            "runtime": newer,
            "plugin": archive,
            "lib": library[1],
        }
        assert older not in catalogue.reads
        assert (archive in catalogue.reads) is (context != "prepared")


@pytest.mark.parametrize(
    ("defer_builds", "needs_helper"),
    [
        pytest.param(True, False, id="wheel-plan"),
        pytest.param(True, True, id="competing-builds"),
        pytest.param(False, False, id="live-without-deferral"),
    ],
)
def test_live_files_only_change_the_plan_if_it_avoids_a_build(
    *, defer_builds: bool, needs_helper: bool
) -> None:
    newer, older = File("client", "2"), File("client", "1")
    high, low = File("lib", "2"), File("lib", "1")
    installed = File("plugin", "2", "installed")
    wheel = File("plugin", "2")
    archive = File("plugin", "1", "sdist")
    helper = File("helper", "1", "sdist")
    host = ArchiveCatalogue(newer, older, high, low, installed, wheel, archive, helper)

    for file, library in (
        (newer, high),
        (archive, high),
        (installed, low),
        (wheel, low),
        (older, low),
    ):
        dependencies = {"lib": VersionRange.singleton(library.version)}
        if file == older and needs_helper:
            dependencies["helper"] = VersionRange.full()
        host.metadata[file] = VersionCandidateMetadata(dependencies, ())

    # The installed copy and wheel have distinct identities at the same version.
    roots = dict.fromkeys(("client", "lib", "plugin"), VersionRange.full())
    session = PythonFileResolution.from_catalogue(
        host,
        roots,
        (),
        {},
        try_live=True,
        defer_builds=defer_builds,
        extend_exact_listings=False,
    )

    result = session.solve()

    assert helper not in host.reads
    if needs_helper or not defer_builds:
        assert result.candidates == {"client": newer, "lib": high, "plugin": archive}
        assert host.reads.count(archive) == 1
    else:
        assert result.candidates == {"client": older, "lib": low, "plugin": installed}
        assert archive not in host.reads


@pytest.mark.parametrize("pinned", ["client", "lib"])
def test_live_files_preserve_a_build_required_by_a_pin(pinned: str) -> None:
    newer, older = File("client", "2"), File("client", "1")
    high, low = File("lib", "2"), File("lib", "1")
    wheel, archive = File("plugin", "2"), File("plugin", "1", "sdist")
    host = ArchiveCatalogue(newer, older, high, low, wheel, archive)
    for file, library in ((newer, high), (older, low), (wheel, low)):
        host.metadata[file] = VersionCandidateMetadata(
            {"lib": VersionRange.singleton(library.version)}, ()
        )
    roots = dict.fromkeys(("client", "plugin"), VersionRange.full())
    roots[pinned] = VersionRange.singleton(Version("2"))

    result = CandidateResolution.from_catalogue(
        host, roots, (), {}, defer_builds=True, extend_exact_listings=False
    ).solve()

    assert result.candidates == {"client": newer, "plugin": archive, "lib": high}
    assert host.reads.count(archive) == 1


@pytest.mark.parametrize("versions", [16, 128])
def test_build_trial_does_not_read_the_entire_client_history(versions: int) -> None:
    clients = [File("client", str(i)) for i in range(1, versions + 1)]
    high, low = File("lib", "2"), File("lib", "1")
    wheel, archive = File("plugin", "2"), File("plugin", "1", "sdist")
    host = ArchiveCatalogue(*clients, high, low, wheel, archive)
    for client in clients:
        host.metadata[client] = VersionCandidateMetadata(
            {"lib": VersionRange.singleton(high.version)}, ()
        )
    host.metadata[wheel] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(low.version)}, ()
    )
    roots = dict.fromkeys(("client", "plugin"), VersionRange.full())

    session = CandidateResolution.from_catalogue(
        host, roots, (), {}, defer_builds=True, extend_exact_listings=False
    )

    result = session.solve()

    assert result.candidates == {"client": clients[-1], "lib": high, "plugin": archive}

    # Four initial choices plus two attempts for each root. Include the
    # original client in the read count.
    client_reads = sum(file.package == "client" for file in host.reads)
    assert client_reads <= 1 + 4 + 2 * len(roots)
    assert host.reads.count(archive) == 1


@pytest.mark.parametrize(("depth", "direct"), [(16, False), (16, True), (64, True)])
def test_build_trial_does_not_replay_a_chain_at_every_level(
    depth: int, *, direct: bool
) -> None:
    high, low = File("lib", "2"), File("lib", "1")
    installed = File("plugin", "2", "installed")
    wheel, archive = File("plugin", "2"), File("plugin", "1", "sdist")
    host = ArchiveCatalogue(high, low, installed, wheel, archive)
    for file in (installed, wheel):
        host.metadata[file] = VersionCandidateMetadata(
            {"lib": VersionRange.singleton(low.version)}, ()
        )

    # Every path ends at lib 2. Changing a middle release cannot help.
    for index in range(depth):
        dependency = (
            {"lib": VersionRange.singleton(high.version)}
            if index == depth - 1
            else {f"step{index + 1}": VersionRange.full()}
        )
        for version in ("1", "2"):
            host.metadata[File(f"step{index}", version)] = VersionCandidateMetadata(
                dependency, ()
            )

    requests = ("step0", "lib", "plugin") if direct else ("step0", "plugin")
    roots = dict.fromkeys(requests, VersionRange.full())
    session = CandidateResolution.from_catalogue(
        host, roots, (), {}, defer_builds=True, extend_exact_listings=False
    )

    result = session.solve()

    assert result.candidates["plugin"] == archive
    assert result.candidates["lib"] == high

    if direct:
        # Allow two passes with a file, metadata and conflict round per file.
        assert session.stats.rounds <= 6 * len(host.metadata)
    else:
        # The indirect conflict has already revisited every level.
        # Replaying it would force a read of the older root as well.
        assert File("step0", "1") not in host.reads


@pytest.mark.parametrize(("transitive", "budget"), [(False, 11), (True, 9)])
def test_missing_dependency_does_not_trigger_a_second_search(
    *, transitive: bool, budget: int
) -> None:
    wheel, archive = File("app", "2"), File("app", "1", "sdist")
    shared = File("shared", "1")
    host = ArchiveCatalogue(wheel, archive, shared)
    full = VersionRange.full()
    if transitive:
        host.metadata[wheel] = VersionCandidateMetadata({"shared": full}, ())
        host.metadata[shared] = VersionCandidateMetadata({"missing": full}, ())
        roots = {"app": full}
    else:
        host.metadata[wheel] = VersionCandidateMetadata(
            {"shared": full, "missing": full}, ()
        )
        roots = {"shared": full, "app": full}

    # Each budget fits one ordinary solve, including the missing dependency
    # conflict and the final check. Neither leaves room for a replay.
    result = CandidateResolution.from_catalogue(
        host,
        roots,
        (),
        {},
        defer_builds=True,
        extend_exact_listings=False,
        max_rounds=budget,
    ).solve()

    assert result.candidates["app"] == archive
    assert host.reads.count(archive) == 1


@pytest.mark.parametrize("older_wheel", [False, True])
def test_live_files_keep_other_wheels_when_deferring_a_build(
    *, older_wheel: bool
) -> None:
    high, low = File("lib", "2"), File("lib", "1")
    wheel, archive = File("plugin", "3"), File("plugin", "2", "sdist")
    fallback = File("plugin", "1")
    host = ArchiveCatalogue(high, low, wheel, archive)
    host.metadata[wheel] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(low.version)}, ()
    )
    if older_wheel:
        host.metadata[fallback] = VersionCandidateMetadata({}, ())

    roots = dict.fromkeys(("lib", "plugin"), VersionRange.full())
    result = CandidateResolution.from_catalogue(
        host, roots, (), {}, defer_builds=True, extend_exact_listings=False
    ).solve()

    assert archive not in host.reads
    if older_wheel:
        assert result.candidates == {"lib": high, "plugin": fallback}
    else:
        assert result.candidates == {"lib": low, "plugin": wheel}


def test_build_deferral_cannot_restore_a_rejected_file() -> None:
    source = File("plugin", "1", "sdist")
    host = ArchiveCatalogue(source)
    host.facts[source] = None
    session = CandidateResolution.from_catalogue(
        host,
        {"plugin": VersionRange.full()},
        (),
        {},
        defer_builds=True,
        extend_exact_listings=False,
    )

    with pytest.raises(ResolutionError) as caught:
        session.solve()

    assert caught.value.incompatibility is not None
    assert not host.reads


def test_build_deferral_keeps_a_first_choice_source_in_release_search() -> None:
    source = File("app", "2", "sdist")
    wheel = File("app", "1")
    host = ArchiveCatalogue(source, wheel)

    # One decision and the completion check leave no room to restart.
    result = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}, defer_builds=True, max_rounds=2
    ).solve()

    assert result.candidates == {"app": source}
    assert host.reads == [source]


@pytest.mark.parametrize("excluded_by", ["root", "constraint", "rejection"])
def test_build_deferral_ignores_unavailable_wheels(excluded_by: str) -> None:
    runtime = File("runtime", "1")
    newest = File("app", "3")
    source = File("app", "2", "sdist")
    wheel = File("app", "1")
    host = ArchiveCatalogue(runtime, newest, source, wheel)
    host.metadata[newest] = VersionCandidateMetadata(
        {"runtime": Requirement("runtime>=2").specifier.to_range()}, ()
    )

    roots = {
        "runtime": VersionRange.singleton(runtime.version),
        "app": VersionRange.full(),
    }
    constraints = {}
    allowed = Requirement("app>=2").specifier.to_range()
    if excluded_by == "root":
        roots["app"] = allowed
    elif excluded_by == "constraint":
        constraints["app"] = allowed
    else:
        host.facts[wheel] = None

    # The two decisions and the completion check fit without a restart.
    result = PythonFileResolution.from_catalogue(
        host,
        roots,
        (),
        constraints,
        defer_builds=True,
        max_rounds=3,
    ).solve()

    assert result.candidates == {"runtime": runtime, "app": source}
    assert wheel not in host.reads


@pytest.mark.parametrize("defer_builds", [False, True])
@pytest.mark.parametrize("transitive", [False, True])
def test_release_search_respects_the_build_preference_after_a_conflict(
    *, defer_builds: bool, transitive: bool
) -> None:
    high, low = File("lib", "2"), File("lib", "1")
    newest = File("plugin", "3")
    source = File("plugin", "2", "sdist")
    oldest = File("plugin", "1")
    helper = File("helper", "1")
    host = ArchiveCatalogue(high, low, newest, source, oldest, helper)

    # A direct conflict is visible during the scan. An indirect conflict
    # only rules out the newest release after the solver selects it.
    if transitive:
        host.metadata[newest] = VersionCandidateMetadata(
            {"helper": VersionRange.full()}, ()
        )
    host.metadata[helper if transitive else newest] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(low.version)}, ()
    )
    roots = {"lib": VersionRange.singleton(high.version), "plugin": VersionRange.full()}

    result = PythonFileResolution.from_catalogue(
        host,
        roots,
        (),
        {},
        try_live=True,
        defer_builds=defer_builds,
        extend_exact_listings=False,
    ).solve()

    if defer_builds:
        assert result.candidates == {"lib": high, "plugin": oldest}
        assert source not in host.reads
    else:
        assert result.candidates == {"lib": high, "plugin": source}
        assert oldest not in host.reads


@pytest.mark.parametrize("try_live", [False, True])
def test_file_search_keeps_a_preferred_source_ahead_of_an_older_wheel(
    *, try_live: bool
) -> None:
    high, low = File("lib", "2"), File("lib", "1")
    newest = File("plugin", "3")
    source = File("plugin", "2", "sdist")
    oldest = File("plugin", "1")
    host = ArchiveCatalogue(high, low, newest, source, oldest)
    host.metadata[newest] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(low.version)}, ()
    )

    result = CandidateResolution.from_catalogue(
        host,
        dict.fromkeys(("lib", "plugin"), VersionRange.full()),
        (),
        {},
        try_live=try_live,
        extend_exact_listings=False,
    ).solve()

    assert result.candidates == {"lib": high, "plugin": source}
    assert oldest not in host.reads


def test_release_scan_preserves_an_archive_when_the_conflict_has_two_parents() -> None:
    left, right = File("left", "1"), File("right", "1")
    library = [File("lib", str(version)) for version in (1, 2, 3)]
    plugin, archive = File("plugin", "2"), File("plugin", "1", "sdist")
    catalogue = ArchiveCatalogue(left, right, *library, plugin, archive)
    for candidate, requirement in (
        (left, "lib<=2"),
        (right, "lib>=2"),
        (plugin, "lib!=2"),
        (archive, "lib==2"),
    ):
        catalogue.metadata[candidate] = VersionCandidateMetadata(
            {"lib": Requirement(requirement).specifier.to_range()}, ()
        )
    roots = dict.fromkeys(("left", "right", "plugin"), VersionRange.full())

    result = PythonFileResolution.from_catalogue(
        catalogue, roots, (), {}, try_live=True
    ).solve()

    assert result.candidates == {
        "left": left,
        "right": right,
        "plugin": archive,
        "lib": library[1],
    }
    assert archive in catalogue.reads


@pytest.mark.parametrize("pin_runtime", [None, "root", "constraint"])
def test_archive_metadata_can_reconsider_a_parent_before_the_next_build(
    pin_runtime: str | None,
) -> None:
    newer, older = File("runtime", "2"), File("runtime", "1")
    library = [File("lib", str(version)) for version in (1, 2, 3)]
    preferred = File("plugin", "2", "sdist")
    fallback = File("plugin", "1", "sdist")
    catalogue = ArchiveCatalogue(newer, older, *library, preferred, fallback)
    for candidate, requirement in (
        (newer, "lib>=2"),
        (preferred, "lib==1"),
        (fallback, "lib==2"),
    ):
        catalogue.metadata[candidate] = VersionCandidateMetadata(
            {"lib": Requirement(requirement).specifier.to_range()}, ()
        )
    roots = dict.fromkeys(("runtime", "plugin"), VersionRange.full())
    constraints = {}
    fixed = VersionRange.singleton(newer.version)
    if pin_runtime == "root":
        roots["runtime"] = fixed
    elif pin_runtime == "constraint":
        constraints["runtime"] = fixed

    session = PythonFileResolution.from_catalogue(
        catalogue, roots, (), constraints, try_live=True
    )
    result = session.solve()

    archives = [file for file in catalogue.reads if file.filename == "sdist"]
    if pin_runtime is not None:
        assert result.candidates == {
            "runtime": newer,
            "plugin": fallback,
            "lib": library[1],
        }
        assert archives == [preferred, fallback]
        assert session.stats.targeted_backtracks == 0
    else:
        assert result.candidates == {
            "runtime": older,
            "plugin": preferred,
            "lib": library[0],
        }
        assert archives == [preferred]


def test_unavailable_dependency_leaves_the_next_archive_available() -> None:
    preferred = File("app", "2", "sdist")
    fallback = File("app", "1", "sdist")
    catalogue = ArchiveCatalogue(preferred, fallback)
    catalogue.metadata[preferred] = VersionCandidateMetadata(
        {"missing": VersionRange.full()}, ()
    )
    session = PythonFileResolution.from_catalogue(
        catalogue, {"app": VersionRange.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"app": fallback}
    assert catalogue.reads == [preferred, fallback]
    assert session.stats.targeted_backtracks == 0


@pytest.mark.parametrize("older_available", [True, False])
def test_release_scan_can_reconsider_a_direct_root_before_an_archive(
    older_available: bool,
) -> None:
    newer, older = File("runtime", "2"), File("runtime", "1")
    guard = File("guard", "1")
    plugin, archive = File("plugin", "2"), File("plugin", "1", "sdist")
    runtimes = (newer, older) if older_available else (newer,)
    catalogue = ArchiveCatalogue(guard, *runtimes, plugin, archive)
    catalogue.metadata[guard] = VersionCandidateMetadata(
        {"runtime": Requirement("runtime>=1").specifier.to_range()}, ()
    )
    catalogue.metadata[plugin] = VersionCandidateMetadata(
        {"runtime": VersionRange.singleton(older.version)}, ()
    )
    roots = dict.fromkeys(("guard", "runtime", "plugin"), VersionRange.full())

    result = PythonFileResolution.from_catalogue(
        catalogue, roots, (), {}, try_live=True
    ).solve()

    if older_available:
        assert result.candidates == {"guard": guard, "runtime": older, "plugin": plugin}
        assert archive not in catalogue.reads
    else:
        assert result.candidates == {
            "guard": guard,
            "runtime": newer,
            "plugin": archive,
        }
        assert archive in catalogue.reads


def test_second_conflict_does_not_hide_a_shared_runtime_requirement() -> None:
    runtime = File("runtime", "2"), File("runtime", "1")
    library = File("library", "2"), File("library", "1")
    plugins = [File("plugin", str(version)) for version in range(1, 9)]
    host = Wheels(*runtime, *library, *plugins)
    for plugin in plugins:
        # Older releases also conflict with the selected library. All of them
        # require runtime 1, even when the library requirement appears first.
        deps = (
            {}
            if plugin == plugins[-1]
            else {"library": VersionRange.singleton(library[1].version)}
        )
        deps["runtime"] = VersionRange.singleton(runtime[1].version)
        host.metadata[plugin] = VersionCandidateMetadata(deps, ())
    roots = dict.fromkeys(("runtime", "library", "plugin"), VersionRange.full())
    session = PythonFileResolution.from_catalogue(host, roots, (), {}, try_live=True)

    assert session.select() == {
        "runtime": runtime[1],
        "library": library[0],
        "plugin": plugins[-1],
    }
    assert plugins[0] not in host.reads


def test_releases_with_different_conflicts_keep_the_selected_runtime() -> None:
    runtime = File("runtime", "2"), File("runtime", "1")
    library = File("library", "2"), File("library", "1")
    plugins = [File("plugin", str(version)) for version in range(1, 6)]
    host = Wheels(*runtime, *library, *plugins)
    host.metadata[plugins[-1]] = VersionCandidateMetadata(
        {"runtime": VersionRange.singleton(runtime[1].version)}, ()
    )
    for plugin in plugins[1:-1]:
        host.metadata[plugin] = VersionCandidateMetadata(
            {"library": VersionRange.singleton(library[1].version)}, ()
        )
    roots = dict.fromkeys(("runtime", "library", "plugin"), VersionRange.full())
    session = PythonFileResolution.from_catalogue(host, roots, (), {}, try_live=True)

    assert session.select() == {
        "runtime": runtime[0],
        "library": library[0],
        "plugin": plugins[0],
    }


def test_extra_requires_its_own_file_when_base_versions_are_equal() -> None:
    first, matching = File("app", "1", "first"), File("app", "1", "matching")
    extra = File("app[x]", "1", "matching")
    host = Wheels(extra, first, matching)
    session = PythonFileResolution.from_catalogue(
        host, {"app[x]": VersionRange.full()}, (), {}, try_live=True
    )

    assert session.solve().candidates == {"app": matching, "app[x]": extra}


def test_extra_skips_refused_base_wheels_within_the_search_budget() -> None:
    bases = [File("app", "1", f"build-{i}") for i in range(12)]
    extras = [File("app[x]", "1", base.filename) for base in bases]
    catalogue = Wheels(*bases, *extras)
    for base in bases[:-1]:
        catalogue.metadata[base] = None
    considered: list[File] = []
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {"app[x]": VersionRange.full()},
        (),
        {},
        max_rounds=30,
        try_live=True,
        on_candidate_considered=considered.append,
    )

    assert session.solve().candidates == {"app": bases[-1], "app[x]": extras[-1]}
    assert catalogue.reads == [*bases, extras[-1]]
    assert set(catalogue.reads).issubset(considered)


def test_extra_fallback_reuses_definitive_base_refusals() -> None:
    bases = [File("app", "1", f"build-{i}") for i in range(12)]
    extras = [File("app[x]", "1", base.filename) for base in bases]
    catalogue = Wheels(*bases, *extras)
    for base in bases:
        catalogue.metadata[base] = None
    session = PythonFileResolution.from_catalogue(
        catalogue, {"app[x]": VersionRange.full()}, (), {}, max_rounds=30, try_live=True
    )

    with pytest.raises(ResolutionError) as failure:
        session.solve()

    assert failure.value.incompatibility is not None
    assert catalogue.reads == bases


def test_conflicting_wheel_does_not_discard_its_same_release_sibling() -> None:
    first, second = File("app", "1", "first"), File("app", "1", "second")
    library = File("lib", "1")
    host = Wheels(first, second, library)
    host.metadata[first] = VersionCandidateMetadata(
        {"lib": VersionRange.singleton(Version("2"))}, ()
    )
    session = PythonFileResolution.from_catalogue(
        host,
        {"app": VersionRange.full(), "lib": VersionRange.singleton(library.version)},
        (),
        {},
        try_live=True,
    )

    assert session.solve().candidates == {"app": second, "lib": library}


def test_incompatible_plugin_releases_leave_the_runtime_conflict_explainable() -> None:
    runtime = File("runtime", "1")
    first, second = File("plugin", "1"), File("plugin", "2")
    host = Wheels(runtime, first, second)
    for plugin in (first, second):
        host.metadata[plugin] = VersionCandidateMetadata(
            {"runtime": VersionRange.singleton(Version("2"))}, ()
        )
    session = PythonFileResolution.from_catalogue(
        host,
        {
            "plugin": VersionRange.full(),
            "runtime": VersionRange.singleton(runtime.version),
        },
        (),
        {},
        try_live=True,
    )

    with pytest.raises(ResolutionError) as failure:
        session.solve()

    assert failure.value.incompatibility is not None
    assert {first, second}.issubset(host.reads)


def test_constraint_can_hide_every_live_release() -> None:
    wheel = File("lib", "1")
    host = Wheels(wheel)
    session = PythonFileResolution.from_catalogue(
        host,
        {"lib": VersionRange.full()},
        (),
        {"lib": VersionRange.singleton(Version("2"))},
        try_live=True,
    )

    with pytest.raises(ResolutionError) as failure:
        session.solve()

    assert failure.value.incompatibility is not None
    assert not host.reads


def test_successful_root_check_reuses_the_order_for_both_listings() -> None:
    app, lib = File("app", "1"), File("lib", "1")
    files = (app, lib, File("lib", "2"))
    catalogue = Wheels(*files)
    session = PythonFileResolution.from_catalogue(
        catalogue,
        dict.fromkeys(("app", "lib"), VersionRange.full()),
        (),
        {"lib": VersionRange.singleton(lib.version)},
        extend_exact_listings=False,
        try_live=True,
    )

    assert session.solve().candidates == {"app": app, "lib": lib}
    assert catalogue.ordering_inputs == len(files)


def test_constrained_root_conflict_stops_before_later_listings() -> None:
    catalogue = Wheels(
        File("app", "1"), File("lib", "1"), File("lib", "3"), File("later", "1")
    )
    roots = dict.fromkeys(("app", "lib", "later"), VersionRange.full())
    session = PythonFileResolution.from_catalogue(
        catalogue,
        roots,
        (),
        {"lib": VersionRange.singleton(Version("2"))},
        extend_exact_listings=False,
        try_live=True,
    )

    with pytest.raises(ResolutionError) as failure:
        session.solve()

    assert failure.value.incompatibility is not None
    assert catalogue.cached_choices("later") is None
    assert not catalogue.reads


@pytest.mark.parametrize("failure", [ResolutionError, ResolutionLimitError])
def test_root_listing_error_keeps_the_file_search_fallback(
    failure: type[ResolutionError],
) -> None:
    class Interrupted(Wheels):
        failed = False

        @override
        def read_choices(self, package: str) -> tuple[File, ...]:
            if not self.failed:
                self.failed = True
                raise failure("listing unavailable")

            return super().read_choices(package)

    app, lib = File("app", "1"), File("lib", "1")
    session = PythonFileResolution.from_catalogue(
        Interrupted(app, lib),
        dict.fromkeys(("app", "lib"), VersionRange.full()),
        (),
        {},
        extend_exact_listings=False,
        try_live=True,
    )

    if failure is ResolutionLimitError:
        with pytest.raises(ResolutionLimitError):
            session.solve()
    else:
        assert session.solve().candidates == {"app": app, "lib": lib}


def test_unread_extra_files_share_the_same_base_version_conflict() -> None:
    base = File("app", "1")
    extra = File("app[x]", "1")
    blocked = File("app[x]", "2")
    sibling = File("app[x]", "2", "sdist")
    roots = {"app[x]": VersionRange.full(), "app": VersionRange.singleton(base.version)}

    def resolve(*files: File) -> int:
        host = Wheels(base, extra, *files)
        session = PythonFileResolution.from_catalogue(
            host, roots, (), {}, try_live=True
        )

        assert session.solve().candidates == {"app": base, "app[x]": extra}
        assert host.reads == [base, extra]
        return session.stats.rounds

    # Neither file at version 2 can change the exact version its extra requires.
    assert resolve(blocked, sibling) == resolve(blocked)


def test_disjoint_extra_range_reconsiders_the_base_in_one_step() -> None:
    newer, older = File("parent", "2"), File("parent", "1")
    base = [File("app", str(version)) for version in range(1, 5)]
    extras = [File("app[x]", str(version)) for version in range(1, 4)]
    catalogue = Wheels(newer, older, *base, *extras)
    catalogue.metadata[newer] = VersionCandidateMetadata(
        {"app": VersionRange.singleton(base[-1].version)}, ()
    )
    catalogue.metadata[older] = VersionCandidateMetadata(
        {"app": VersionRange.singleton(base[0].version)}, ()
    )
    considered: list[File] = []
    session = PythonFileResolution.from_catalogue(
        catalogue,
        {
            "parent": VersionRange.full(),
            "app[x]": Requirement("app<4").specifier.to_range(),
        },
        (),
        {},
        try_live=True,
        on_candidate_considered=considered.append,
    )

    assert session.solve().candidates == {
        "parent": older,
        "app": base[0],
        "app[x]": extras[0],
    }
    assert [file for file in considered if file.package == "app[x]"] == [extras[0]]


@pytest.mark.parametrize("base_rejected", [False, True])
def test_an_extra_alternative_requires_its_own_base_file(
    *, base_rejected: bool
) -> None:
    newer, older = File("app", "2"), File("app", "1")
    extra, live = File("app[x]", "2"), File("app[x]", "1")
    source = File("app", "2", "sdist")
    sibling = File("app[x]", "2", "sdist")
    host = Wheels(newer, older, extra, live, source, sibling)
    if base_rejected:
        host.facts[source] = None
    host.metadata[extra] = VersionCandidateMetadata(
        {"missing": VersionRange.full()}, ()
    )

    result = PythonFileResolution.from_catalogue(
        host, {"app[x]": VersionRange.full()}, (), {}, try_live=True
    ).solve()

    if base_rejected:
        assert result.candidates == {"app": older, "app[x]": live}
        assert sibling not in host.reads
    else:
        assert result.candidates == {"app": source, "app[x]": sibling}
        assert sibling in host.reads


@pytest.mark.parametrize("root", ["app", "parent"])
def test_backtrack_the_hub_without_preparing_older_requested_releases(
    root: str,
) -> None:
    apps = [File("app", str(v)) for v in range(1, 5)]
    parents = [File("parent", str(v)) for v in range(1, 6)]
    newer, compatible = File("hub", "2"), File("hub", "1")
    runtimes = [File("runtime", str(v)) for v in (1, 2, 3)]
    host = Wheels(*apps, *parents, newer, compatible, *runtimes)

    for app in apps:
        host.metadata[app] = VersionCandidateMetadata(
            {"parent": VersionRange.full()}, ()
        )
    for parent in parents:
        host.metadata[parent] = VersionCandidateMetadata(
            {"runtime": VersionRange.singleton(runtimes[0].version)}, ()
        )
    host.metadata[newer] = VersionCandidateMetadata(
        {"runtime": VersionRange.singleton(runtimes[-1].version)}, ()
    )

    solution = PythonFileResolution.from_catalogue(
        host,
        {root: VersionRange.full(), "hub": VersionRange.full()},
        (),
        {},
        try_live=True,
    ).solve()

    assert solution.candidates["hub"] == compatible
    requested = apps if root == "app" else parents
    assert solution.candidates[root] == requested[-1]
    assert [file for file in host.reads if file.package == root] == [requested[-1]]


@pytest.mark.property
@given(
    declarations=st.lists(
        st.tuples(st.integers(1, 3), st.integers(1, 3)), min_size=1, max_size=7
    ),
    available=st.sets(st.integers(1, 3)),
)
def test_release_search_selects_the_first_compatible_file(
    declarations: list[tuple[int, int]], available: set[int]
) -> None:
    # Equal release numbers can carry different dependency metadata.
    apps = [
        File("app", str(release), f"wheel-{index}")
        for index, (release, _) in enumerate(declarations)
    ]
    libraries = {version: File("lib", str(version)) for version in available}
    host = Wheels(*apps, *libraries.values())
    eligible = []
    for file, (_, required) in zip(apps, declarations, strict=True):
        host.metadata[file] = VersionCandidateMetadata(
            {"lib": VersionRange.singleton(Version(str(required)))}, ()
        )
        if required in libraries:
            eligible.append((file, libraries[required]))

    session = PythonFileResolution.from_catalogue(
        host, {"app": VersionRange.full()}, (), {}, try_live=True
    )
    if not eligible:
        with pytest.raises(ResolutionError) as failure:
            session.solve()
        assert failure.value.incompatibility is not None
        return

    # max preserves the finder's order between eligible wheels at the same version.
    app, library = max(eligible, key=lambda pair: pair[0].version)
    assert session.solve().candidates == {"app": app, "lib": library}
