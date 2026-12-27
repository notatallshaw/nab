"""Exercise build policy for dynamic index sdist metadata."""

from __future__ import annotations

from unittest.mock import Mock

import pytest
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version

from nab_provider._provider import build_remote, metadata_resolver
from nab_provider.errors import UnsupportedSdistError
from nab_provider.index.files import DistFile
from nab_provider.index.store import sdist_artifact_key
from nab_provider.metadata import WheelMetadata
from nab_provider.policy import BuildPolicy
from nab_provider.provider import Provider
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_coordinator, make_sdist, make_wheel, pkg_override

DYNAMIC_SDIST_METADATA = WheelMetadata(
    name="pkg", version=Version("1.0"), dynamic=frozenset({"Requires-Dist"})
)
DYNAMIC_PKG_INFO = (
    "Metadata-Version: 2.2\nName: pkg\nVersion: 1.0\nDynamic: Requires-Dist\n"
)
BUILT = WheelMetadata(name="pkg", version=Version("1.0"))


@pytest.fixture
def index_sdist_builders(monkeypatch: pytest.MonkeyPatch) -> frozenset[BuildPolicy]:
    """Return policies that send a dynamic index sdist to a backend."""
    monkeypatch.setattr(build_remote, "build_remote_sdist", Mock(return_value=BUILT))

    building: set[BuildPolicy] = set()
    for policy in BuildPolicy:
        provider = Provider(
            make_coordinator(listings={"pkg": [make_sdist()]}), build_policy=policy
        )
        try:
            metadata = metadata_resolver.resolve_dynamic_sdist(
                provider, ("pkg", Version("1.0")), DYNAMIC_SDIST_METADATA
            )
        except UnsupportedSdistError:
            continue
        assert metadata is BUILT
        building.add(policy)
    return frozenset(building)


def test_only_build_remote_builds_index_sdists(
    index_sdist_builders: frozenset[BuildPolicy],
) -> None:
    assert index_sdist_builders == {BuildPolicy.BUILD_REMOTE}


@pytest.mark.parametrize("has_other_sdist", [False, True])
def test_build_requires_an_sdist_for_the_requested_version(
    has_other_sdist: bool,
) -> None:
    files: list[DistFile] = [make_wheel()]
    if has_other_sdist:
        files.append(make_sdist("2.0"))
    provider = Provider(make_coordinator(files), build_policy=BuildPolicy.BUILD_REMOTE)
    provider.fetch_versions("pkg")

    with pytest.raises(UnsupportedSdistError, match="no sdist is available"):
        build_remote.build_remote_sdist(provider, "pkg", Version("1.0"))


def test_build_passes_the_listed_archive_hashes_to_the_host() -> None:
    sdist = make_sdist(hashes=(("sha256", "0" * 64),))
    build = Mock(return_value=BUILT)
    port = make_coordinator([sdist], build_sdist=build)
    provider = Provider(port, build_policy=BuildPolicy.BUILD_REMOTE)
    provider.fetch_versions("pkg")

    assert build_remote.build_remote_sdist(provider, "pkg", Version("1.0")) is BUILT

    build.assert_called_once_with(port, "pkg", "1.0", sdist.url, sdist.hashes, None)


@pytest.mark.parametrize(
    ("python", "requires_python", "override", "accepted"),
    [
        ("3.12.0", ">=3.13", None, False),
        ("3.12.0", ">=3.10", None, True),
        (None, ">=3.13", None, True),
        ("3.14.0rc1", ">=3.14", None, True),
        ("3.9", ">=3.9.2", None, True),
        ("3.12.0", ">=3.13", ">=3.9", True),
        ("3.12.0", ">=3.10", ">=3.13", False),
    ],
)
def test_built_sdist_requires_python(
    python: str | None, requires_python: str, override: str | None, *, accepted: bool
) -> None:
    version = Version("1.0")
    built = WheelMetadata(
        name="pkg", version=version, requires_python=SpecifierSet(requires_python)
    )
    sdist = make_sdist()
    port = make_coordinator([sdist], build_sdist=Mock(return_value=built))
    provider = Provider(
        port,
        target=None if python is None else ResolveTarget.for_host_python(python),
        build_policy=BuildPolicy.BUILD_REMOTE,
        package_overrides=(
            () if override is None else (pkg_override("pkg", requires_python=override),)
        ),
    )
    # Isolate the built metadata check from the listing's Requires-Python filter.
    provider.versions_cache["pkg"] = [(version, sdist)]

    if accepted:
        assert build_remote.build_remote_sdist(provider, "pkg", version) is built
    else:
        with pytest.raises(UnsupportedSdistError, match="built sdist requires Python"):
            build_remote.build_remote_sdist(provider, "pkg", version)


@pytest.mark.parametrize(("name", "version"), [("different", "1.0"), ("pkg", "2.0")])
def test_built_sdist_must_match_the_requested_candidate(
    name: str, version: str
) -> None:
    built = WheelMetadata(name=name, version=Version(version))
    port = make_coordinator([make_sdist()], build_sdist=Mock(return_value=built))
    provider = Provider(port, build_policy=BuildPolicy.BUILD_REMOTE)
    provider.fetch_versions("pkg")

    with pytest.raises(UnsupportedSdistError, match="does not match"):
        build_remote.build_remote_sdist(provider, "pkg", Version("1.0"))


def test_cached_build_rejection_preserves_the_original_error() -> None:
    version = Version("1.0")
    built = WheelMetadata(
        name="pkg", version=version, requires_python=SpecifierSet(">=3.13")
    )
    port = make_coordinator(
        [make_sdist()],
        sdist_pkg_info=DYNAMIC_PKG_INFO,
        build_sdist=Mock(return_value=built),
    )
    provider = Provider(
        port,
        target=ResolveTarget.for_host_python("3.12.0"),
        build_policy=BuildPolicy.BUILD_REMOTE,
    )

    with pytest.raises(
        UnsupportedSdistError, match=r"built sdist requires Python >=3\.13"
    ) as first:
        provider.get_dependencies("pkg", version)
    with pytest.raises(UnsupportedSdistError) as second:
        provider.get_dependencies("pkg", version)

    assert str(second.value) == str(first.value)


def test_reconciled_sdist_dependencies_are_reused_across_targets() -> None:
    version = Version("1.0")
    sdist = make_sdist()
    port = make_coordinator([sdist])
    reconciled = WheelMetadata(
        name="pkg", version=version, requires_dist=[Requirement("shared-dep")]
    )
    key = sdist_artifact_key(str(version), sdist.url)
    # New raw metadata invalidates the reconciled record.
    port.index.store_sdist_metadata("pkg", key, DYNAMIC_PKG_INFO)
    port.index.store_resolved_sdist_metadata("pkg", key, reconciled)

    for platform in ("linux_x86_64", "windows_amd64"):
        target = ResolveTarget.for_declared(
            python_version="3.12", spec=PlatformSpec(platform)
        )
        provider = Provider(port, target=target, build_policy=BuildPolicy.NEVER)

        assert set(provider.get_dependencies("pkg", version)) == {"shared-dep"}

    assert not port.calls_to("request_sdist")
