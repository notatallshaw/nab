"""Shared preparation preserves each target's artifact and dependency answers."""

from __future__ import annotations

import gc
import weakref
from collections.abc import Callable, Sequence
from functools import partial
from unittest.mock import patch

import pytest
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag
from packaging.version import Version

from nab_provider._compat import override
from nab_provider._provider.listings import candidate_views
from nab_provider._provider.listings.candidate_views import CandidatePreparation
from nab_provider._provider.listings.record_counts import RecordCounter
from nab_provider.errors import (
    MetadataHashMismatchError,
    SiblingMetadataDivergenceError,
)
from nab_provider.index.files import DistFile, SdistFile, WheelFile
from nab_provider.index.snapshot import ListingSnapshot
from nab_provider.policy import DistPolicy
from nab_provider.provider import ListingFilterCache, Provider
from nab_provider.stats import ProviderStats
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec, TagSet, wheel_tag_set
from nab_provider.testing import (
    make_coordinator,
    make_metadata,
    make_sdist,
    make_wheel,
    pkg_override,
)

from ..declared_target import target


class _RejectingTags(TagSet):
    @override
    def accepts(self, wheel_filename: str) -> bool:
        return False


def version_range(text: str) -> VersionRange:
    return SpecifierSet(text).to_range()


def test_parsed_tag_groups_preserve_filename_admission() -> None:
    tags = target().tags
    assert tags is not None
    for filename in (
        "pkg-1-py3-none-any.whl",
        "pkg-1-cp312-cp312-manylinux_2_17_x86_64.whl",
        "pkg-1-cp312-cp312-win_amd64.whl",
    ):
        parsed = wheel_tag_set(filename)
        assert parsed is not None
        assert tags.accepts_tags(parsed) == tags.accepts(filename)
        assert tags.accepts_tags(parsed) == tags.accepts(filename)


def test_empty_and_invalid_wheel_views() -> None:
    tags = target().tags

    assert tags is not None
    assert CandidatePreparation([]).for_tags(tags).distributions == ()

    bad = make_wheel(tag="bad")
    view = CandidatePreparation([(Version("1"), bad)]).for_tags(tags)

    assert view.distributions == ()
    assert view.tag_exclusions == ((Version("1"), 1),)
    assert view.empty_versions == 1
    assert view.count_matching(VersionRange.full()) == 0
    assert view.count_matching(VersionRange.full()) == 0


def test_bulk_preparation_keeps_filename_lifetime_inside_the_snapshot() -> None:
    class Filename(str):
        """Make the filename's lifetime observable."""

        __slots__ = ("__weakref__",)

    filename = Filename("bulk_cache_lifetime-1-py3-none-any.whl")
    reference = weakref.ref(filename)
    wheel = WheelFile(
        filename,
        url="https://example.com/wheel.whl",
        version="1",
        requires_python=None,
        has_metadata=False,
        upload_time=None,
    )
    before = wheel_tag_set.cache_info()
    prepared = CandidatePreparation([(Version("1"), wheel)])
    after = wheel_tag_set.cache_info()

    assert (after.hits, after.misses) == (before.hits, before.misses)

    del prepared, wheel, filename
    gc.collect()

    assert reference() is None


def test_snapshot_matching_requires_row_identity_and_order() -> None:
    rows: list[tuple[Version, DistFile]] = [
        (Version("1"), make_wheel("1")),
        (Version("2"), make_sdist("2")),
    ]
    preparation = CandidatePreparation(rows)

    assert preparation.matches_records(rows.copy())
    assert not preparation.matches_records(rows[:-1])
    assert not preparation.matches_records(list(reversed(rows)))
    assert not preparation.matches_records([(version, dist) for version, dist in rows])
    assert CandidatePreparation([]).matches_records([])


@pytest.mark.parametrize("integer_fallback", [False, True])
def test_projection_preserves_unordered_identity_runs_and_equal_versions(
    monkeypatch: pytest.MonkeyPatch, integer_fallback: bool
) -> None:
    if integer_fallback:
        monkeypatch.setattr(candidate_views, "_GROUP_CODEPOINT_MAX", 0)
    first, second, equal_first, third = map(Version, ("1", "2", "1.0", "3"))
    refused = make_wheel("1", tag="cp312-cp312-win_amd64")
    accepted = make_wheel("2")
    rows: list[tuple[Version, DistFile]] = [
        (first, refused),
        (second, accepted),
        (first, refused),
        (equal_first, accepted),
        (third, refused),
        (Version("4"), make_sdist("4")),
    ]
    tags = target().tags
    assert tags is not None
    view = CandidatePreparation(rows).for_tags(tags)

    assert view.distributions == (rows[1], rows[3], rows[5])
    assert view.tag_exclusions == ((first, 2), (third, 1))
    assert view.empty_versions == 1

    separate = CandidatePreparation(
        [(first, refused), (equal_first, refused)]
    ).for_tags(tags)

    assert separate.tag_exclusions == ((first, 1), (equal_first, 1))
    assert separate.empty_versions == 1


def test_identical_python_snapshots_share_views_and_replay_counters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    preparations: list[CandidatePreparation] = []
    original = CandidatePreparation.__init__

    def initialize(
        prepared: CandidatePreparation,
        distributions: Sequence[tuple[Version, DistFile]],
    ) -> None:
        preparations.append(prepared)
        original(prepared, distributions)

    monkeypatch.setattr(CandidatePreparation, "__init__", initialize)
    files: list[WheelFile | SdistFile] = [make_wheel("1"), make_sdist("2")]
    port = make_coordinator(files)
    cache = ListingFilterCache(3, target_count=3)
    providers = [
        Provider(port, target(python), listing_filter_cache=cache)
        for python in ("3.12", "3.13", "3.14")
    ]
    for provider in providers:
        result = provider.filter_distributions("pkg", files)
        assert [str(version) for version, _ in result] == ["2", "1"]
        assert provider.stats.distributions_seen == 2
    first, second, third = [provider.prepared_listings["pkg"] for provider in providers]

    assert first is second is third
    assert len(preparations) == 1


def test_source_records_and_distinct_equal_version_objects() -> None:
    tags = target(platform="windows_amd64").tags
    assert tags is not None
    rows: list[tuple[Version, DistFile]] = [
        (Version("2"), make_wheel("2", tag="cp312-cp312-manylinux_2_17_x86_64")),
        (Version("1"), make_wheel("1", tag="cp312-cp312-manylinux_2_17_x86_64")),
        (Version("1.0"), make_sdist("1.0")),
        (Version("1.0"), make_wheel("1.0", tag="cp312-cp312-manylinux_2_17_x86_64")),
    ]
    view = CandidatePreparation(rows).for_tags(tags)

    assert view.distributions == (rows[2],)
    assert sum(count for _, count in view.tag_exclusions) == 3
    assert view.empty_versions == 1
    assert view.count_matching(VersionRange.full()) == 1
    assert view.count_matching(version_range(">=2")) == 0
    assert view.count_matching(VersionRange.full()) == 1


def test_cache_hit_does_not_walk_every_file_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = [make_wheel(str(i)) for i in range(1, 9)]
    port = make_coordinator(files)
    cache = ListingFilterCache(target_count=2)
    first = Provider(port, target(), listing_filter_cache=cache)
    first.filter_distributions("pkg", files)
    calls = 0
    original = TagSet.accepts_tags

    def count(tags: TagSet, group: frozenset[Tag]) -> bool:
        nonlocal calls
        calls += 1
        return original(tags, group)

    monkeypatch.setattr(TagSet, "accepts_tags", count)
    second = Provider(
        port, target(platform="windows_amd64"), listing_filter_cache=cache
    )
    result = second.filter_distributions("pkg", files)

    assert len(result) == len(files)
    assert calls == 1

    result.clear()

    assert len(second.filter_distributions("pkg", files)) == len(files)


def test_identical_admission_keeps_each_targets_wheel_ranking() -> None:
    specific = make_wheel("1", tag="cp312-none-any")
    generic = make_wheel("1")

    assert specific.metadata_url is not None
    assert generic.metadata_url is not None
    port = make_coordinator(
        [specific, generic],
        metadata_by_url={
            specific.metadata_url: make_metadata("pkg", "1", "specific-dep"),
            generic.metadata_url: make_metadata("pkg", "1", "generic-dep"),
        },
    )
    cache = ListingFilterCache(target_count=2)
    first = Provider(port, target(), listing_filter_cache=cache)
    second = Provider(port, target(), listing_filter_cache=cache)
    first.wheel_tags = TagSet((("cp312", "none", "any"), ("py3", "none", "any")))
    second.wheel_tags = TagSet((("py3", "none", "any"), ("cp312", "none", "any")))

    assert set(first.get_dependencies("pkg", Version("1"))) == {"specific-dep"}
    assert set(second.get_dependencies("pkg", Version("1"))) == {"generic-dep"}


def test_same_wheel_metadata_is_evaluated_for_each_target() -> None:
    wheel = make_wheel("1")
    port = make_coordinator(
        [wheel],
        metadata_text=make_metadata(
            "pkg",
            "1",
            "linux-dep; sys_platform == 'linux'",
            "win-dep; sys_platform == 'win32'",
        ),
    )
    cache = ListingFilterCache(target_count=2)
    linux = Provider(port, target(), listing_filter_cache=cache)
    windows = Provider(
        port, target(platform="windows_amd64"), listing_filter_cache=cache
    )

    assert set(linux.get_dependencies("pkg", Version("1"))) == {"linux-dep"}
    assert set(windows.get_dependencies("pkg", Version("1"))) == {"win-dep"}


def test_custom_provider_filter_keeps_its_matching_semantics() -> None:
    class FirstOnly(Provider):
        @override
        def filter_distributions(
            self, normalized: str, files: Sequence[WheelFile | SdistFile]
        ) -> list[tuple[Version, DistFile]]:
            return super().filter_distributions(normalized, files)[:1]

    files = [make_wheel("1"), make_wheel("2")]
    provider = FirstOnly(
        make_coordinator(files),
        target(),
        listing_filter_cache=ListingFilterCache(target_count=2),
    )
    filtered = provider.filter_distributions("pkg", files)

    assert provider.count_matching_records("pkg", VersionRange.full(), filtered) == 1


def test_provider_counts_are_independent_of_the_shared_view() -> None:
    files: list[DistFile] = [make_wheel("1"), make_sdist("1.0"), make_wheel("2")]
    port = make_coordinator(files)
    cache = ListingFilterCache(target_count=2)
    first = Provider(port, target(), listing_filter_cache=cache)
    second = Provider(port, target(), listing_filter_cache=cache)
    rows = first.filter_distributions("pkg", files)
    other = second.filter_distributions("pkg", files)
    assert first.prepared_listings["pkg"] is second.prepared_listings["pkg"]

    versions = first.versions_only("pkg", rows)
    first.version_record_counts["pkg"].clear()

    assert versions == [Version("2"), Version("1")]
    assert second.count_matching_records("pkg", version_range("==1"), other) == 2
    assert second.versions_only("pkg", other) == versions


def test_versions_only_respects_reordered_rows() -> None:
    files = [make_wheel("1"), make_wheel("2")]
    provider = Provider(
        make_coordinator(files),
        target(),
        listing_filter_cache=ListingFilterCache(target_count=2),
    )
    rows = provider.filter_distributions("pkg", files)
    rows.reverse()

    versions = provider.versions_only("pkg", rows)

    assert versions == [Version("1"), Version("2")]


@pytest.mark.parametrize("target_count", [1, 2], ids=["direct", "prepared"])
def test_record_counts_index_only_queries_needing_bounds(
    target_count: int,
) -> None:
    files = [
        make_wheel("1.0"),
        make_wheel("1.0", tag="py2.py3-none-any"),
        make_wheel("2.0"),
    ]
    provider = Provider(
        make_coordinator(files),
        target(),
        listing_filter_cache=ListingFilterCache(target_count=target_count),
    )
    versions = provider.filter_distributions("pkg", files)
    assert ("pkg" in provider.prepared_listings) == (target_count == 2)

    count = partial(provider.count_matching_records, "pkg", versions=versions)
    with patch.object(
        RecordCounter,
        "_build_index",
        autospec=True,
        side_effect=RecordCounter._build_index,
    ) as build_index:
        assert count(VersionRange.full()) == 3
        assert count(VersionRange.full(admit_arbitrary=False)) == 3
        assert count(VersionRange.empty()) == 0
        assert count(version_range("===1.0")) == 2
        build_index.assert_not_called()

        assert count(version_range("<2")) == 2
        assert count(version_range(">=2")) == 1
        assert count(version_range("===1.0")) == 2
        build_index.assert_called_once()


def test_custom_cache_can_filter_without_populating_native_entries() -> None:
    class Uncached(ListingFilterCache):
        @override
        def filtered(
            self,
            package: str,
            python_version: str | None,
            stats: ProviderStats,
            compute: Callable[[], list[tuple[Version, DistFile]]],
        ) -> list[tuple[Version, DistFile]]:
            return compute()

    files = [make_wheel("1")]
    provider = Provider(
        make_coordinator(files), target(), listing_filter_cache=Uncached(target_count=2)
    )

    assert len(provider.filter_distributions("pkg", files)) == 1


def test_custom_tag_admission_and_payload_release_use_normal_filter() -> None:
    files = [make_wheel("1")]
    provider = Provider(
        make_coordinator(files),
        target(),
        listing_filter_cache=ListingFilterCache(target_count=2),
    )
    provider.wheel_tags = _RejectingTags((("py3", "none", "any"),))

    assert provider.filter_distributions("pkg", files) == []
    assert provider.stats.excluded_by_wheel_tags == 1

    refused = make_wheel("1", tag="cp312-cp312-win_amd64")
    releasing = Provider(
        make_coordinator([refused]),
        target(),
        listing_filter_cache=ListingFilterCache(target_count=2),
        release_refused_wheels=True,
    )

    assert releasing.filter_distributions("pkg", [refused]) == []
    assert refused.url == ""


def test_tied_sibling_metadata_is_still_checked_after_view_reuse() -> None:
    first = make_wheel("1")
    sibling = make_wheel("1.0")
    port = make_coordinator([first, sibling])

    assert first.metadata_url is not None
    assert sibling.metadata_url is not None
    port.index.store_metadata(
        "pkg", "1", make_metadata("pkg", "1", "a"), metadata_url=first.metadata_url
    )
    port.index.store_metadata(
        "pkg", "1", make_metadata("pkg", "1", "b"), metadata_url=sibling.metadata_url
    )
    cache = ListingFilterCache(target_count=2)
    Provider(port, target(), listing_filter_cache=cache).filter_distributions(
        "pkg", [first, sibling]
    )
    provider = Provider(
        port, target(platform="windows_amd64"), listing_filter_cache=cache
    )
    with pytest.raises(SiblingMetadataDivergenceError):
        provider.get_dependencies("pkg", Version("1"))


def test_metadata_integrity_error_is_not_hidden_by_preparation() -> None:
    wheel = make_wheel("1")
    port = make_coordinator([wheel])
    cache = ListingFilterCache(target_count=2)
    Provider(port, target(), listing_filter_cache=cache).filter_distributions(
        "pkg", [wheel]
    )
    assert wheel.metadata_url is not None
    port.index.store_metadata_error(
        "pkg", "1", MetadataHashMismatchError("wrong digest"), wheel.metadata_url
    )
    provider = Provider(
        port, target(platform="windows_amd64"), listing_filter_cache=cache
    )
    with pytest.raises(MetadataHashMismatchError):
        provider.get_dependencies("pkg", Version("1"))


def test_single_target_does_not_prepare_candidate_views(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = 0
    original = CandidatePreparation.__init__

    def count(
        prepared: CandidatePreparation,
        distributions: Sequence[tuple[Version, DistFile]],
    ) -> None:
        nonlocal calls
        calls += 1
        original(prepared, distributions)

    monkeypatch.setattr(CandidatePreparation, "__init__", count)
    files = [make_wheel("1")]
    provider = Provider(
        make_coordinator(files),
        target(),
        listing_filter_cache=ListingFilterCache(target_count=1),
    )
    result = provider.filter_distributions("pkg", files)

    assert len(result) == 1
    assert provider.count_matching_records("pkg", VersionRange.full(), result) == 1
    assert calls == 0


def test_python_admission_precedes_shared_tag_projection() -> None:
    files = [
        make_wheel("1", requires_python=">=3.12"),
        make_wheel("2", requires_python="<3.12"),
    ]
    port = make_coordinator(files)
    cache = ListingFilterCache(2, target_count=2)
    first = Provider(port, target("3.11"), listing_filter_cache=cache)
    second = Provider(port, target("3.12"), listing_filter_cache=cache)

    assert [
        str(version) for version, _ in first.filter_distributions("pkg", files)
    ] == ["2"]
    assert [
        str(version) for version, _ in second.filter_distributions("pkg", files)
    ] == ["1"]


@pytest.mark.parametrize(
    ("python", "implementation", "spec"),
    [
        ("3.12", "cpython", PlatformSpec("linux_x86_64", runs_on_libc=(2, 17))),
        (
            "3.12",
            "cpython",
            PlatformSpec("linux_x86_64", libc="musl", runs_on_libc=(1, 2)),
        ),
        ("3.12", "pypy", PlatformSpec("linux_x86_64")),
        ("3.12", "pypy", PlatformSpec("linux_x86_64", pypy_abi="pp80")),
        ("3.13", "cpython", PlatformSpec("linux_x86_64", free_threaded=True)),
        ("3.12", "cpython", PlatformSpec("macos_arm64", runs_on_macos=(14, 0))),
        ("3.12", "cpython", PlatformSpec("windows_arm64")),
    ],
)
def test_preparation_preserves_declared_tag_rules(
    python: str, implementation: str, spec: PlatformSpec
) -> None:
    environment = ResolveTarget.for_declared(
        python_version=python, spec=spec, implementation=implementation
    )
    files = [
        make_wheel("1", tag=tag)
        for tag in (
            "py3-none-any",
            "cp312-cp312-manylinux_2_17_x86_64",
            "cp312-cp312-musllinux_1_2_x86_64",
            "pp312-pypy312_pp73-manylinux_2_17_x86_64",
            "pp312-pypy312_pp80-manylinux_2_17_x86_64",
            "cp313-cp313t-manylinux_2_17_x86_64",
            "cp312-cp312-macosx_14_0_arm64",
            "cp312-cp312-win_arm64",
        )
    ]
    port = make_coordinator(files)
    cached = Provider(
        port, environment, listing_filter_cache=ListingFilterCache(target_count=2)
    )
    fresh = Provider(port, environment)

    assert cached.filter_distributions("pkg", files) == fresh.filter_distributions(
        "pkg", files
    )
    assert cached.stats == fresh.stats
    assert cached.tag_excluded_wheels_by_version == fresh.tag_excluded_wheels_by_version


def _saved_listing(files: list[DistFile]) -> ListingSnapshot:
    """Return a Linux selection as a later resolve would read it."""
    provider = Provider(
        make_coordinator(files),
        target(),
        listing_filter_cache=ListingFilterCache(),
        defer_yanked=True,
    )
    original = ListingSnapshot(files)
    provider.filter_listing_source("pkg", original)
    return ListingSnapshot(lambda: files, filters=original.filters_for_storage())


def _sharing_providers(files: list[DistFile]) -> tuple[Provider, Provider]:
    """Share the same coordinator and filter cache across two targets."""
    port = make_coordinator(files)
    cache = ListingFilterCache(target_count=2)
    linux = Provider(port, target(), listing_filter_cache=cache, defer_yanked=True)
    windows = Provider(
        port,
        target(platform="windows_amd64"),
        listing_filter_cache=cache,
        defer_yanked=True,
    )
    return linux, windows


def test_saved_selection_reuses_counts_and_checks_each_tag_group_once() -> None:
    files: list[DistFile] = [make_wheel("1"), make_wheel("2"), make_sdist("2")]
    snapshot = _saved_listing(files)
    linux, windows = _sharing_providers(files)
    rows = linux.filter_listing_source("pkg", snapshot)
    assert linux.count_matching_records("pkg", version_range("==2"), rows) == 2

    with patch.object(
        TagSet, "accepts_tags", autospec=True, side_effect=TagSet.accepts_tags
    ) as check:
        restored = windows.filter_listing_source("pkg", snapshot)

    check.assert_called_once()
    assert windows.prepared_listings["pkg"] is linux.prepared_listings["pkg"]
    assert windows.count_matching_records("pkg", version_range("==1"), restored) == 1
    assert restored == rows
    assert restored is not rows
    assert snapshot.loaded_files() is None

    restored.clear()
    assert windows.filter_listing_source("pkg", snapshot) == rows


def test_saved_selection_rechecks_the_wheels_on_a_replacement_page() -> None:
    original: list[DistFile] = [make_wheel("1")]
    replacement: list[DistFile] = [
        make_wheel("2", tag="cp312-cp312-manylinux_2_17_x86_64")
    ]
    linux, windows = _sharing_providers(original)
    linux.filter_listing_source("pkg", _saved_listing(original))

    restored = windows.filter_listing_source("pkg", _saved_listing(replacement))

    assert restored == []
    assert windows.stats.excluded_by_wheel_tags == 1


def test_saved_selection_keeps_current_target_tag_checks() -> None:
    files: list[DistFile] = [
        make_wheel("2", tag="cp312-cp312-manylinux_2_17_x86_64"),
        make_wheel("1"),
    ]
    snapshot = _saved_listing(files)
    linux, windows = _sharing_providers(files)
    linux.filter_listing_source("pkg", snapshot)

    restored = windows.filter_listing_source("pkg", snapshot)

    assert restored == [(Version("1"), files[1])]
    assert windows.stats.excluded_by_wheel_tags == 1


def test_unbound_provider_keeps_wheels_omitted_by_saved_target() -> None:
    files: list[DistFile] = [make_wheel("1", tag="cp312-cp312-win_amd64")]
    snapshot = _saved_listing(files)
    unbound = Provider(
        make_coordinator(files),
        listing_filter_cache=ListingFilterCache(),
        defer_yanked=True,
    )

    restored = unbound.filter_listing_source("pkg", snapshot)

    assert restored == [(Version("1"), files[0])]


def test_saved_selection_respects_a_custom_range_filter() -> None:
    class CustomRange(VersionRange):
        pass

    files: list[DistFile] = [make_wheel("1")]
    snapshot = _saved_listing(files)
    linux, windows = _sharing_providers(files)
    rows = linux.filter_listing_source("pkg", snapshot)
    assert linux.count_matching_records("pkg", VersionRange.full(), rows) == 1

    restored = windows.filter_listing_source("pkg", snapshot)
    with patch.object(CustomRange, "filter", return_value=iter(())):
        count = windows.count_matching_records("pkg", CustomRange.full(), restored)

    assert count == 0


@pytest.mark.parametrize(
    ("wheel_tag", "python", "rebuilt"),
    [
        ("py2.py3-none-any", "3.12", False),
        ("cp312-cp312-manylinux_2_17_x86_64", "3.12", True),
        ("cp312-cp312-win_amd64", "3.12", True),
        ("py3-none-any", "3.13", True),
    ],
)
def test_saved_linux_filter_for_windows(
    wheel_tag: str, python: str, *, rebuilt: bool
) -> None:
    files: list[DistFile] = [
        make_wheel("1", tag=wheel_tag),
        make_sdist("2"),
        make_wheel("3", requires_python=">=3.13"),
    ]
    port = make_coordinator(files)
    linux = Provider(
        port, target(), defer_yanked=True, listing_filter_cache=ListingFilterCache()
    )
    original = ListingSnapshot(lambda: files)
    linux.filter_listing_source("pkg", original)

    snapshot = ListingSnapshot(lambda: files, filters=original.filters_for_storage())
    windows = target(python, "windows_amd64")
    cached = Provider(
        port, windows, defer_yanked=True, listing_filter_cache=ListingFilterCache()
    )
    fresh = Provider(port, windows, defer_yanked=True)

    assert cached.filter_listing_source("pkg", snapshot) == fresh.filter_distributions(
        "pkg", files
    )
    assert cached.stats == fresh.stats
    assert cached.tag_excluded_wheels_by_version == fresh.tag_excluded_wheels_by_version
    assert snapshot.changed is rebuilt


@pytest.mark.parametrize(("page_size", "retained"), [(5, 2), (6, 3), (7, 3)])
def test_saved_platform_filters_fit_the_source_page(
    page_size: int, retained: int
) -> None:
    platforms = (
        "manylinux_2_17_x86_64",
        "win_amd64",
        "macosx_11_0_arm64",
        "manylinux_2_17_aarch64",
        "win32",
        "win_arm64",
        "macosx_11_0_x86_64",
    )
    files: list[DistFile] = [
        make_wheel("1", tag=f"py3-none-{platform}")
        for platform in platforms[:page_size]
    ]
    port = make_coordinator(files)
    saved = {}
    keys = []
    for environment in (
        target("3.11", "linux_x86_64"),
        target("3.12", "windows_amd64"),
        target("3.11", "macos_arm64"),
        target("3.12", "linux_aarch64"),
    ):
        snapshot = ListingSnapshot(lambda: files, filters=saved)
        provider = Provider(
            port,
            environment,
            defer_yanked=True,
            listing_filter_cache=ListingFilterCache(),
        )
        choices = provider.filter_listing_source("pkg", snapshot)
        assert len(choices) == 1
        saved = snapshot.filters_for_storage()
        keys.append(next(reversed(saved)))

    # Each target admits one wheel and records rejections for one version.
    assert list(saved) == keys[-retained:]
    restored = ListingSnapshot(lambda: files, filters=saved)
    assert restored.lookup(keys[-1]) == saved[keys[-1]]
    assert list(restored.filters_for_storage()) == [keys[-1]]

    changed_policy = keys[-1]._replace(release="1")
    changed = ListingSnapshot(lambda: files, filters=saved)
    changed.complete()
    changed.remember(changed_policy, saved[keys[-1]])
    assert list(changed.filters_for_storage()) == [changed_policy]


def test_snapshot_filter_rechecks_custom_tags_and_unknown_preferences() -> None:
    wheel = make_wheel("1")
    snapshot = ListingSnapshot(lambda: [wheel])
    port = make_coordinator([], package="pkg")
    port.index.store_listing("pkg", snapshot)
    cache = ListingFilterCache(target_count=2)
    first = Provider(port, target(), defer_yanked=True, listing_filter_cache=cache)
    assert first.fetch_versions("pkg") == [(Version("1"), wheel)]

    custom = Provider(
        port,
        target(),
        defer_yanked=True,
        listing_filter_cache=ListingFilterCache(),
        release_refused_wheels=True,
    )
    custom.wheel_tags = _RejectingTags((("py3", "none", "any"),))
    original_url = wheel.url

    assert custom.fetch_versions("pkg") == []
    assert wheel.url == original_url

    restricted = Provider(
        port,
        target(),
        defer_yanked=True,
        listing_filter_cache=ListingFilterCache(target_count=2),
    )
    restricted.prepare_preferred_releases({"other": Version("1")})
    assert restricted.fetch_versions("pkg") == []

    ordinary = Provider(port, target())
    assert ordinary.fetch_versions("pkg") == [(Version("1"), wheel)]


def test_snapshot_filter_honors_a_new_package_rule() -> None:
    wheel = make_wheel("1")
    snapshot = ListingSnapshot(lambda: [wheel])
    port = make_coordinator([], package="pkg")
    port.index.store_listing("pkg", snapshot)
    provider = Provider(
        port,
        target(),
        defer_yanked=True,
        listing_filter_cache=ListingFilterCache(target_count=2),
    )
    assert provider.fetch_versions("pkg") == [(Version("1"), wheel)]

    overridden = Provider(
        port,
        target(),
        defer_yanked=True,
        listing_filter_cache=ListingFilterCache(target_count=2),
        package_overrides=(pkg_override("pkg", dist_policy=DistPolicy.SDIST_ONLY),),
    )
    assert overridden.fetch_versions("pkg") == []
