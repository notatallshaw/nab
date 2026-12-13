"""Prepared catalogue reads retain exact identities and distinguish unknown metadata."""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_candidates._compat import override
from nab_candidates.release_search import PythonFileResolution
from nab_candidates.resolution import CandidateResolution
from nab_candidates.versions import (
    VersionCandidate,
    VersionCandidateCatalogue,
    VersionCandidateMetadata,
    is_pin,
)
from nab_resolver.errors import ResolutionError, ResolutionInvariantError


class Catalogue(VersionCandidateCatalogue[VersionCandidate, VersionCandidateMetadata]):
    """Supply fixed listing and metadata reads while recording their acquisition."""

    def __init__(self) -> None:
        super().__init__(unavailable_reason="metadata is not present")
        self.listing_reads = 0
        self.metadata_reads: list[VersionCandidate] = []
        self.unknown = VersionCandidate("unknown", Version("1"), yanked=False)
        self.rejected = VersionCandidate("rejected", Version("1"), yanked=False)
        self.data = VersionCandidateMetadata({}, ())

    @staticmethod
    @override
    def base_name(package: str) -> str:
        return package

    @override
    def read_choices(self, package: str) -> tuple[VersionCandidate, ...]:
        self.listing_reads += 1
        if package == "empty":
            return ()

        return tuple(
            VersionCandidate(package, Version(version), yanked=False)
            for version in ("1", "1", "1.0")
        )

    @override
    def read_candidate(
        self, candidate: VersionCandidate
    ) -> VersionCandidateMetadata | None:
        self.metadata_reads.append(candidate)
        if candidate == self.unknown:
            self.unavailable.add(candidate)
            return None

        return None if candidate == self.rejected else self.data


def test_listing_cache_retains_distinct_version_text() -> None:
    catalogue = Catalogue()
    candidates = catalogue.choices("sample")

    assert [candidate.label for candidate in candidates] == ["1", "1.0"]
    assert candidates[0].version == candidates[1].version
    assert candidates[0].base == "sample"
    assert catalogue.choices("sample") is candidates
    assert catalogue.listing_reads == 1


def test_metadata_cache_keeps_rejection_separate_from_unavailability() -> None:
    catalogue = Catalogue()
    accepted = catalogue.choices("sample")[0]

    assert catalogue.prepare(accepted) is catalogue.data
    assert catalogue.prepare(accepted) is catalogue.data
    assert catalogue.prepare(catalogue.rejected) is None
    assert catalogue.prepare(catalogue.rejected) is None
    assert catalogue.prepare(catalogue.unknown) is None
    assert catalogue.prepare(catalogue.unknown) is None

    assert catalogue.facts == {accepted: catalogue.data, catalogue.rejected: None}
    assert catalogue.unavailable == {catalogue.unknown}
    assert catalogue.metadata_reads == [accepted, catalogue.rejected, catalogue.unknown]


def test_empty_listing_is_cached() -> None:
    catalogue = Catalogue()

    assert catalogue.choices("empty") == ()
    assert catalogue.choices("empty") == ()
    assert catalogue.listing_reads == 1


def test_default_base_candidate_preserves_the_artifact_version() -> None:
    catalogue = Catalogue()
    extra = VersionCandidate("sample[feature]", Version("1.0"), yanked=True)

    base = catalogue.base_candidate(extra)

    assert base == VersionCandidate("sample", Version("1.0"), yanked=True)
    assert catalogue.base_candidate(base) is base


def test_inconsistent_base_is_rejected_before_metadata_is_read() -> None:
    catalogue = Catalogue()
    extra = VersionCandidate("sample[feature]", Version("1"), yanked=False)

    with pytest.raises(ResolutionInvariantError):
        catalogue.prepare(extra)

    assert not catalogue.metadata_reads


@pytest.mark.parametrize("try_live", [False, True])
def test_bracketed_extra_respects_base_root_with_default_identity(
    try_live: bool,
) -> None:
    base = VersionCandidate("app", Version("1"), yanked=False)
    extra = VersionCandidate("app[x]", Version("2"), yanked=False)

    class BracketedCatalogue(Catalogue):
        @staticmethod
        @override
        def base_name(package: str) -> str:
            return package.partition("[")[0]

        @override
        def read_choices(self, package: str) -> tuple[VersionCandidate, ...]:
            return tuple(
                choice for choice in (base, extra) if choice.package == package
            )

    host = BracketedCatalogue()
    session = PythonFileResolution.from_catalogue(
        host,
        {"app": VersionRange.singleton(base.version), "app[x]": VersionRange.full()},
        (),
        {},
        try_live=try_live,
    )

    with pytest.raises(ResolutionError) as caught:
        session.solve()

    assert caught.value.incompatibility is not None


def test_extended_record_fields_distinguish_files_at_the_same_release() -> None:
    class FileCandidate(VersionCandidate):
        __slots__ = ("filename",)
        __record_fields__ = (*VersionCandidate.__slots__, "filename")

        def __init__(self, filename: str) -> None:
            super().__init__("sample", Version("1.0"), yanked=False)
            self.filename = filename

    first = FileCandidate("sample-1.0-1-py3-none-any.whl")
    second = FileCandidate("sample-1.0-2-py3-none-any.whl")

    assert {first, second} == {first, FileCandidate(second.filename)}
    assert len({first, second}) == 2


@pytest.mark.parametrize(
    ("prereleases", "expected"),
    [
        (None, ["2.0", "2", "1", "3b1", "!4", "!5b1"]),
        (True, ["3b1", "2.0", "2", "1", "!5b1", "!4"]),
        (False, ["2.0", "2", "1", "!4"]),
    ],
)
def test_release_batches_preserve_host_prerelease_policy_and_label_order(
    prereleases: bool | None, expected: list[str]
) -> None:
    class OrderedCatalogue(Catalogue):
        @override
        def candidate_prereleases(self, package: str) -> bool | None:
            assert package == "sample"
            return prereleases

    catalogue = OrderedCatalogue()
    choices = [
        VersionCandidate("sample", Version(version), yanked=yanked)
        for version, yanked in (
            ("3b1", False),
            ("1", False),
            ("4", True),
            ("2.0", False),
            ("2", False),
            ("5b1", True),
        )
    ]
    actual = catalogue.order_candidates("sample", VersionRange.full(), choices)

    assert [
        ("!" if candidate.yanked else "") + candidate.label for candidate in actual
    ] == expected
    assert catalogue.metadata_reads == []
    assert catalogue.order_candidates("sample", VersionRange.empty(), choices) == []


@pytest.mark.parametrize("previews", [False, True])
def test_unbounded_order_preserves_configured_prereleases(previews: bool) -> None:
    catalogue = Catalogue()
    stable = VersionCandidate("sample", Version("1"), yanked=False)
    preview = VersionCandidate("sample", Version("2rc1"), yanked=False)
    allowed = VersionRange.full(prereleases=previews)

    ordered = catalogue.order_candidates("sample", allowed, [stable, preview])

    assert ordered == ([preview, stable] if previews else [stable])


def test_automatic_fallback_skips_prereleases_admitted_with_finals() -> None:
    catalogue = Catalogue()
    choices = [
        VersionCandidate("sample", Version(label), yanked=False)
        for label in ("1", "2rc1", "4", "5rc1")
    ]
    allowed = (
        Requirement("sample>=2rc1,<3").specifier.to_range()
        | Requirement("sample>=4").specifier.to_range()
    )

    ordered = catalogue.order_candidates("sample", allowed, choices)

    assert [item.label for item in ordered] == ["4", "2rc1", "5rc1"]


def test_ordered_listing_tracks_prerelease_policy_and_replaced_listing() -> None:
    class ChangingCatalogue(Catalogue):
        prereleases: bool | None = None

        @override
        def candidate_prereleases(self, package: str) -> bool | None:
            return self.prereleases

    host = ChangingCatalogue()
    stable = VersionCandidate("sample", Version("1"), yanked=False)
    preview = VersionCandidate("sample", Version("2rc1"), yanked=False)
    host.candidates["sample"] = (stable, preview)
    allowed = VersionRange.full()

    assert tuple(host.ordered("sample", allowed)) == (stable, preview)

    host.prereleases = True
    assert tuple(host.ordered("sample", allowed)) == (preview, stable)

    host.candidates["sample"] = (stable,)
    assert tuple(host.ordered("sample", allowed)) == (stable,)


def test_ordered_rechecks_installer_batch_preferences() -> None:
    class InstallerCatalogue(Catalogue):
        reverse = False

        @override
        def candidate_order_revision(self, package: str) -> bool:
            return self.reverse

        @override
        def order_candidate_batch(
            self, package: str, candidates: Sequence[VersionCandidate]
        ) -> list[VersionCandidate]:
            return list(reversed(candidates)) if self.reverse else list(candidates)

    host = InstallerCatalogue()
    allowed = VersionRange.full()
    listing = host.choices("sample")

    first = host.ordered("sample", allowed)
    assert first == listing
    assert host.ordered("sample", allowed) is first

    host.reverse = True
    assert host.ordered("sample", allowed) == listing[::-1]


def test_automatic_fallback_keeps_an_admitted_prerelease_without_a_final() -> None:
    catalogue = Catalogue()
    choice = VersionCandidate("sample", Version("2b1"), yanked=False)

    assert catalogue.order_candidates("sample", VersionRange.full(), [choice]) == [
        choice
    ]


def test_prepared_version_catalogue_resolves_a_permitted_yanked_file() -> None:
    class Wheels(Catalogue):
        @override
        def read_choices(self, package: str) -> tuple[VersionCandidate, ...]:
            return (VersionCandidate(package, Version("1"), yanked=package == "dep"),)

        @override
        def read_candidate(
            self, candidate: VersionCandidate
        ) -> VersionCandidateMetadata:
            if candidate.package == "app":
                requirement = Requirement("dep==1")
                return VersionCandidateMetadata(
                    {"dep": requirement.specifier.to_range()}, (requirement,)
                )

            return VersionCandidateMetadata({}, ())

    catalogue = Wheels()
    root = Requirement("app")
    approved = Requirement("DeP==1")
    session = CandidateResolution.from_catalogue(
        catalogue,
        {root.name: catalogue.full_range()},
        tuple(req for req in (root, approved) if is_pin(req)),
        {},
        try_live=True,
    )

    solution = session.solve()

    dep = solution.candidates["dep"]
    assert dep.package == dep.base == "dep"
    assert dep.label == "1"
    assert dep.yanked
    assert catalogue.range_contains(
        dep,
        catalogue.intersect_ranges(
            catalogue.full_range(), approved.specifier.to_range()
        ),
    )
    assert catalogue.base_candidate(dep) == dep
    assert solution.edges == (("app", "dep"),)
    assert solution.admission_sources["dep"] == ("input pin DeP==1",)
