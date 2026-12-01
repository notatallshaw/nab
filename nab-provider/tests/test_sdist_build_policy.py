"""Exercise build policy for dynamic index sdist metadata."""

from __future__ import annotations

import pytest
from packaging.version import Version

from nab_provider._provider import build_remote, metadata_resolver
from nab_provider.errors import UnsupportedSdistError
from nab_provider.metadata import WheelMetadata
from nab_provider.policy import BuildPolicy
from nab_provider.provider import Provider
from nab_provider.testing import make_coordinator, make_sdist

DYNAMIC_SDIST_METADATA = WheelMetadata(
    name="pkg", version=Version("1.0"), dynamic=frozenset({"Requires-Dist"})
)
BUILT = WheelMetadata(name="pkg", version=Version("1.0"))


@pytest.fixture
def index_sdist_builders(monkeypatch: pytest.MonkeyPatch) -> frozenset[BuildPolicy]:
    """Return policies that send a dynamic index sdist to a backend."""
    monkeypatch.setattr(
        build_remote, "build_remote_sdist", lambda *args, **kwargs: BUILT
    )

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
