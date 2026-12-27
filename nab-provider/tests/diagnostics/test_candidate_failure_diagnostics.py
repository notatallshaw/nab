"""Diagnostics for candidates the provider rejects after listing admission."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_provider._provider.listings import diagnostics as diagnosis_mod
from nab_provider.errors import MetadataError
from nab_provider.provider import Provider
from nab_provider.testing import make_coordinator, make_sdist, make_wheel
from nab_resolver.ranges import Range

from ..provider_fixtures import PYTHON_312, short_reason


def rendered_reason(provider: Provider, package: str) -> str:
    """Return the diagnostic and its details."""
    diagnostic = provider.get_no_versions_reason(package)
    assert diagnostic is not None
    return "\n".join(diagnostic.lines(verbose=True))


def metadata_block(version: str) -> dict[Version, diagnosis_mod.MetadataBlock]:
    """Record missing metadata for one version of the test package."""
    return {
        Version(version): diagnosis_mod.MetadataBlock(f"No metadata for foo=={version}")
    }


class TestCandidateFailureDiagnostics:
    """Explain look-ahead blockers and preserve the cause of each ban."""

    def test_lookahead_blockers_filtered_by_package(self) -> None:
        """A candidate's diagnostic excludes blockers recorded for other packages."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        version = Version("1.0")

        # Each pending store contains a blocker from an earlier package.
        provider.pending_blocks[("other", "bar", version)].append(version)
        provider.pending_range_blocks[
            ("other", "baz", SpecifierSet("<2.0").to_range())
        ].append(version)
        provider.pending_self_blocks[
            ("other", SpecifierSet("==5.0").to_range())
        ].append(version)
        provider.pending_root_blocks[
            (
                "other",
                "qux",
                SpecifierSet("==2.0").to_range(),
                SpecifierSet("==1.0").to_range(),
            )
        ].append(version)

        assert provider._capture_lookahead_blockers("foo") == ([], ())

    def test_incompatible_self_dependency_hint_names_the_required_backend(self) -> None:
        provider = Provider(make_coordinator())
        provider.pending_self_blocks[("foo", SpecifierSet(">=2").to_range())].append(
            Version("1")
        )
        provider.receive_partial_solution_hint(
            {"foo": Range.singleton(Version("1"))}, {}
        )

        with pytest.raises(
            TypeError, match=r"'foo' uses .*Range.*range_type=VersionRange"
        ):
            provider._capture_lookahead_blockers("foo")

    def test_metadata_ban_loses_to_a_reason_that_names_a_cause(self) -> None:
        """A blocker line names a cause, so it outranks the metadata summary."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        blocker = diagnosis_mod.Blocker(
            diagnosis_mod.BlockerKind.HELD,
            "bar",
            (SpecifierSet("==2.0").to_range(),),
            SpecifierSet("<2.0").to_range(),
        )
        provider._no_versions_reasons["foo"] = diagnosis_mod.NoVersionsReason(
            diagnosis_mod.ReasonKind.BLOCKERS, blockers=(blocker,)
        )

        provider.record_metadata_ban("foo", metadata_block("1.0"))

        assert short_reason(provider, "foo") == (
            "every version in range needs bar in ==2.0, but the resolve holds bar in <2.0"
        )

    @pytest.mark.parametrize(
        "recorded",
        [
            pytest.param(
                diagnosis_mod.NoVersionsReason(diagnosis_mod.ReasonKind.NO_MATCH),
                id="no-match",
            ),
            pytest.param(
                diagnosis_mod.NoVersionsReason(
                    diagnosis_mod.ReasonKind.NO_MATCH,
                    version_range=SpecifierSet(">=2").to_range(),
                ),
                id="filtered-in-range",
            ),
        ],
    )
    def test_metadata_ban_outranks_a_generic_reason(
        self, recorded: diagnosis_mod.NoVersionsReason
    ) -> None:
        """The ban wins over the lines that say only that nothing matched.

        A sibling requirement over a range the ban emptied records one of
        these first, so arrival order alone would bury the metadata cause.
        """
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        provider._no_versions_reasons["foo"] = recorded

        provider.record_metadata_ban("foo", metadata_block("1.0"))

        assert short_reason(provider, "foo") == (
            "every version in range was rejected on its metadata"
        )

    def test_metadata_ban_unions_the_blocks_of_every_scan(self) -> None:
        """Versions banned by a later scan are counted with the earlier ones."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)

        provider.record_metadata_ban("foo", metadata_block("5.0"))
        provider.record_metadata_ban("foo", metadata_block("3.0"))

        assert rendered_reason(provider, "foo") == (
            "every version in range was rejected on its metadata"
            "\nNo metadata for foo==5.0"
            "\nNo metadata for foo==3.0"
        )

    def test_root_ban_outranks_a_generic_reason(self) -> None:
        """A root ban takes precedence over a generic no-match reason."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        provider._no_versions_reasons["foo"] = diagnosis_mod.NoVersionsReason(
            diagnosis_mod.ReasonKind.NO_MATCH
        )

        provider.record_root_ban(
            "foo",
            "bar",
            SpecifierSet("==2.0").to_range(),
            SpecifierSet("==1.0").to_range(),
            [Version("5.0")],
        )

        assert short_reason(provider, "foo") == (
            "5.0 needs bar in ==2.0, but your project requires bar ==1.0"
        )

    def test_root_ban_unions_the_versions_of_every_scan(self) -> None:
        """Repeated records combine banned versions without duplicates."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        declared = SpecifierSet("==2.0").to_range()
        root_range = SpecifierSet("==1.0").to_range()

        provider.record_root_ban("foo", "bar", declared, root_range, [Version("5.0")])
        provider.record_root_ban(
            "foo", "bar", declared, root_range, [Version("5.0"), Version("4.0")]
        )

        assert short_reason(provider, "foo") == (
            "5.0 and 4.0 need bar in ==2.0, but your project requires bar ==1.0"
        )

    def test_two_root_bans_leave_their_ranges_to_the_detail(self) -> None:
        """Multiple root constraints retain their ranges in Diagnostic.detail."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)

        provider.record_root_ban(
            "foo",
            "bar",
            SpecifierSet("==2.0").to_range(),
            SpecifierSet("==1.0").to_range(),
            [Version("5.0")],
        )
        provider.record_root_ban(
            "foo",
            "baz",
            SpecifierSet(">=7.0").to_range(),
            SpecifierSet("<7.0").to_range(),
            [Version("4.0")],
        )

        assert rendered_reason(provider, "foo") == (
            "some versions are blocked by bar and baz"
            "\n5.0 needs bar in ==2.0, but your project requires bar ==1.0"
            "\n4.0 needs baz in >=7.0, but your project requires baz <7.0"
        )

    def test_a_root_ban_and_a_metadata_ban_are_reported_together(self) -> None:
        """Root and metadata rejections appear in the same diagnostic."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)

        provider.record_root_ban(
            "foo",
            "bar",
            SpecifierSet("==2.0").to_range(),
            SpecifierSet("==1.0").to_range(),
            [Version("5.0")],
        )
        provider.record_metadata_ban("foo", metadata_block("4.0"))

        assert rendered_reason(provider, "foo") == (
            "some versions are blocked by bar or rejected on their metadata"
            "\n5.0 needs bar in ==2.0, but your project requires bar ==1.0"
            "\nNo metadata for foo==4.0"
        )

    def test_metadata_ban_outside_the_failed_clause_is_not_its_reason(self) -> None:
        """Metadata failures outside the failed range are excluded."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        provider._no_versions_reasons["foo"] = diagnosis_mod.NoVersionsReason(
            diagnosis_mod.ReasonKind.NO_MATCH,
            version_range=SpecifierSet(">=2").to_range(),
        )

        provider.record_metadata_ban("foo", metadata_block("1.0"))

        assert (
            short_reason(provider, "foo", SpecifierSet(">=2").to_range())
            == "no version matches the requirement"
        )

    def test_root_ban_outside_the_failed_clause_is_not_its_reason(self) -> None:
        """Root bans are limited to versions in the failed range."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)
        provider._no_versions_reasons["foo"] = diagnosis_mod.NoVersionsReason(
            diagnosis_mod.ReasonKind.NO_MATCH,
            version_range=SpecifierSet(">=6.0").to_range(),
        )

        provider.record_root_ban(
            "foo",
            "bar",
            SpecifierSet("==2.0").to_range(),
            SpecifierSet("==1.0").to_range(),
            [Version("5.0")],
        )

        assert (
            short_reason(provider, "foo", SpecifierSet(">=6.0").to_range())
            == "no version matches the requirement"
        )

    def test_a_root_ban_names_only_the_versions_the_clause_named(self) -> None:
        """A narrowed failure range restricts the reported banned versions."""
        coordinator = make_coordinator([], package="foo")
        provider = Provider(coordinator)

        provider.record_root_ban(
            "foo",
            "bar",
            SpecifierSet("==2.0").to_range(),
            SpecifierSet("==1.0").to_range(),
            [Version("5.0"), Version("4.0")],
        )

        assert short_reason(provider, "foo", SpecifierSet("<5.0").to_range()) == (
            "4.0 needs bar in ==2.0, but your project requires bar ==1.0"
        )

    def test_a_ban_beside_a_filtered_sdist_keeps_the_filter_it_named(self) -> None:
        """The metadata diagnosis retains the filter and its remedy."""
        coordinator = make_coordinator(
            [
                make_wheel(
                    "1.0", has_metadata=False, upload_time="2026-01-01T00:00:00Z"
                ),
                make_sdist("1.0", upload_time="2026-01-20T00:00:00Z"),
            ]
        )
        provider = Provider(
            coordinator,
            target=PYTHON_312,
            uploaded_prior_to=datetime(2026, 1, 10, tzinfo=timezone.utc),
        )

        with pytest.raises(MetadataError) as excinfo:
            provider.get_dependencies("pkg", Version("1.0"))

        provider.record_metadata_ban(
            "pkg",
            {
                Version("1.0"): diagnosis_mod.MetadataBlock(
                    str(excinfo.value), excinfo.value.filtered_sdist_version
                )
            },
        )
        provider.record_root_ban(
            "pkg",
            "bar",
            SpecifierSet("==2.0").to_range(),
            SpecifierSet("==1.0").to_range(),
            [Version("2.0")],
        )

        diagnostic = provider.get_no_versions_reason("pkg")

        assert diagnostic is not None
        assert diagnostic.short == (
            "some versions are blocked by bar or rejected on their metadata"
        )
        assert diagnostic.detail == (
            "2.0 needs bar in ==2.0, but your project requires bar ==1.0",
            "pkg 1.0 has no PEP 658 metadata on the index",
            (
                "the uploaded-prior-to cutoff 2026-01-10T00:00:00+00:00 excluded"
                " pkg-1.0.tar.gz, uploaded at 2026-01-20T00:00:00Z"
            ),
        )
        assert diagnostic.suggestions[0].action == (
            'set packages."pkg".uploaded-prior-to = false'
        )

        assert diagnostic.suggestions[0].action == (
            'set packages."pkg".uploaded-prior-to = false'
        )
