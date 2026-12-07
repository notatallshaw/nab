"""Admission failures retain actionable evidence from the final search proof."""

from __future__ import annotations

from functools import partial

import pytest
from packaging.requirements import Requirement

from nab_project.resolve import resolve_with_coordinator
from nab_provider.diagnostics import ResolutionMessage
from nab_provider.index.files import SdistFile
from nab_provider.policy import DistPolicy, MetadataPolicy
from nab_provider.provider import Provider
from nab_provider.requirements.inputs import build_resolver_inputs
from nab_provider.sources.vcs_admission import VcsConfig
from nab_provider.targets.markers import dependency_marker_holds
from nab_provider.targets.model import ResolveTarget
from nab_provider.testing import make_sdist
from nab_provider.yanked.search import YankSearchProvider
from nab_resolver.diagnostics import error_message
from nab_resolver.errors import ResolutionError
from nab_resolver.types import RootRequirement

from ..yanked_releases import make_release_coordinator


@pytest.mark.parametrize("dependency", ["leaf", "leaf[x]"])
@pytest.mark.parametrize("refusal", ["zip", "python", "absent"])
def test_admission_failure_reports_transitive_listing_refusal(
    dependency: str, refusal: str
) -> None:
    port = make_release_coordinator(
        [("mid", str(version), False, [dependency]) for version in range(1, 4)]
        + [("timeout", "2", True, []), ("timeout", "2", False, [])]
    )
    suffix = ".zip" if refusal == "zip" else ".tar.gz"
    files = (
        []
        if refusal == "absent"
        else [
            SdistFile(
                f"leaf-1{suffix}",
                f"https://example.test/leaf-1{suffix}",
                "1",
                ">=99" if refusal == "python" else None,
                None,
            )
        ]
    )
    port.index.store_listing("leaf", files)

    result = resolve_with_coordinator(
        port,
        [ResolveTarget.for_host()],
        [Requirement("mid"), Requirement("timeout")],
    )
    error = result.target_results[0].error

    assert error is not None
    message = error_message(error)
    assert isinstance(message, ResolutionMessage)
    compact = str(error)
    verbose = message.render(verbose=True)
    assert "FileMetadataKey" not in compact
    assert "YankAdmissionKey" not in compact
    assert "grounded yanked-file admission" not in compact
    assert "leaf:" in compact
    if refusal == "zip":
        assert "legacy ZIP sdists require allow-zip-sdists = true" in compact
        assert 'try: set packages."leaf".allow-zip-sdists = true' in compact
        assert "project-wide allow-zip-sdists" in verbose
    elif refusal == "python":
        assert "no file supports Python" in compact
        assert ">=99" in verbose
        assert "allow-zip-sdists" not in compact
    else:
        assert "package not found on any configured index" in compact


def test_failure_uses_the_dependency_range_before_suggesting_zip_permission() -> None:
    port = make_release_coordinator(
        [("mid", str(version), False, ["leaf>=2"]) for version in range(1, 4)]
        + [("timeout", "2", True, []), ("timeout", "2", False, [])]
    )
    port.index.store_listing(
        "leaf",
        [SdistFile("leaf-1.zip", "https://example.test/leaf-1.zip", "1", None, None)],
    )

    result = resolve_with_coordinator(
        port, [ResolveTarget.for_host()], [Requirement("mid"), Requirement("timeout")]
    )
    error = result.target_results[0].error

    assert error is not None
    assert "leaf:" in str(error)
    assert "allow-zip-sdists = true" not in str(error)
    assert "allow-zip-sdists = true" not in error_message(error).render(verbose=True)


def test_failure_ignores_rejections_outside_its_proof() -> None:
    port = make_release_coordinator(
        [("mid", "1", False, ["missing"]), ("discarded", "1", False, [])]
    )
    url = "https://example.test/discarded-1-False.whl.metadata"
    port.index.store_metadata("discarded", "1", "invalid metadata", metadata_url=url)
    declarations = [Requirement("mid")]
    inputs = build_resolver_inputs(
        declarations,
        VcsConfig(),
        environment=ResolveTarget.for_host().marker_env,
        marker_holds=dependency_marker_holds,
    )
    factory = partial(Provider, port, defer_yanked=True)
    search = YankSearchProvider.from_requirements(
        factory(), factory, inputs.roots, declarations, {}, preferences={}
    )
    discarded = search.catalogue.choices("discarded")[0]
    assert search.catalogue.prepare(discarded) is None
    assert discarded in search.catalogue.rejections

    with pytest.raises(ResolutionError) as caught:
        search.resolve()

    message = str(caught.value)
    assert "missing:" in message
    assert "discarded" not in message
    assert "Last metadata rejection" not in message


def test_failure_reports_each_relevant_metadata_rejection() -> None:
    port = make_release_coordinator(
        [("mid", str(version), False, ["broken"]) for version in range(1, 4)]
        + [("timeout", "2", True, []), ("timeout", "2", False, [])]
        + [("broken", version, False, []) for version in ("1", "2")]
    )
    for version in ("1", "2"):
        port.index.store_metadata(
            "broken",
            version,
            "invalid metadata",
            metadata_url=f"https://example.test/broken-{version}-False.whl.metadata",
        )

    result = resolve_with_coordinator(
        port, [ResolveTarget.for_host()], [Requirement("mid"), Requirement("timeout")]
    )
    error = result.target_results[0].error

    assert error is not None
    assert isinstance(error.args[0], ResolutionMessage)
    assert "broken:" in str(error)
    assert str(error).count("broken:") == 1
    verbose = error_message(error).render(verbose=True)
    assert "broken==1" in verbose
    assert "broken==2" in verbose
    assert "Last metadata rejection" not in str(error)


@pytest.mark.parametrize("name", ["leaf", "leaf[x]"])
def test_root_failure_with_a_nonempty_listing_reports_the_original_domain(
    name: str,
) -> None:
    port = make_release_coordinator(
        [("leaf", "1", False, [])], {("leaf", "1", False): ("x",)}
    )
    declarations = [Requirement(name + ">=2")]
    inputs = build_resolver_inputs(
        declarations,
        VcsConfig(),
        environment=ResolveTarget.for_host().marker_env,
        marker_holds=dependency_marker_holds,
    )
    factory = partial(Provider, port, defer_yanked=True)
    search = YankSearchProvider.from_requirements(
        factory(), factory, inputs.roots, declarations, {}, preferences={}
    )

    with pytest.raises(ResolutionError) as caught:
        search.resolve()

    assert "leaf:" in str(caught.value)
    assert "no version matches" in str(caught.value)
    assert "FileMetadataKey" not in str(caught.value)


def test_an_earlier_broad_failure_does_not_supply_a_zip_remedy_for_a_narrow_root() -> (
    None
):
    port = make_release_coordinator([])
    port.index.store_listing(
        "leaf",
        [SdistFile("leaf-1.zip", "https://example.test/leaf-1.zip", "1", None, None)],
    )
    declarations = [Requirement("leaf>=2")]
    inputs = build_resolver_inputs(
        declarations,
        VcsConfig(),
        environment=ResolveTarget.for_host().marker_env,
        marker_holds=dependency_marker_holds,
    )
    factory = partial(Provider, port, defer_yanked=True)
    provider = factory()
    assert (
        provider.choose_version("leaf", Requirement("leaf").specifier.to_range())
        is None
    )
    search = YankSearchProvider.from_requirements(
        provider, factory, inputs.roots, declarations, {}, preferences={}
    )

    with pytest.raises(ResolutionError) as caught:
        search.resolve()

    assert "leaf:" in str(caught.value)
    assert "allow-zip-sdists = true" not in str(caught.value)
    verbose = error_message(caught.value).render(verbose=True)
    assert "allow-zip-sdists = true" not in verbose


def test_install_artifact_identity_failure_does_not_invent_a_listing_refusal() -> None:
    port = make_release_coordinator([("leaf", "1", False, [])])
    files = port.index.get_listing("leaf")
    assert files is not None
    port.index.store_listing("leaf", [*files, make_sdist("1.0", package="leaf")])
    requirements = [Requirement("leaf===1")]
    allowed = requirements[0].specifier.to_range()
    factory = partial(
        Provider,
        port,
        defer_yanked=True,
        dist_policy=DistPolicy.SDIST_ONLY,
        metadata_policy=MetadataPolicy.PREFER_WHEEL,
    )
    search = YankSearchProvider.from_requirements(
        factory(),
        factory,
        [RootRequirement("leaf", allowed)],
        requirements,
        {},
        preferences={},
    )

    with pytest.raises(ResolutionError) as caught:
        search.resolve()

    # The wheel matches the identity pin, but the installable source has another label.
    assert any(
        version in allowed
        for version, _ in search.catalogue.provider.versions_cache["leaf"]
    )
    assert [candidate.label for candidate in search.catalogue.choices("leaf")] == [
        "1.0"
    ]
    assert not search.catalogue.facts
    assert port.calls_to("build_sdist_metadata") == []

    message = caught.value.args[0]
    assert isinstance(message, ResolutionMessage)
    assert message.entries == ()
    assert (
        str(caught.value)
        == "no solution satisfies the requirements and yanked-file policy"
    )
