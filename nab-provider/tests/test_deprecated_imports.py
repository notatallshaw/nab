import pytest

from nab_provider.targets.model import ResolveTarget


def test_deprecated_target_import() -> None:
    with pytest.warns(DeprecationWarning, match=r"nab_provider\.targets\.model"):
        from nab_provider.target import ResolveTarget as OldResolveTarget

    assert OldResolveTarget is ResolveTarget
