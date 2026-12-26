import pytest

from nab_project.lockfile.model import TargetLock
from nab_provider.requirements.declarations import DependencyDeclaration


def test_deprecated_declarations_import() -> None:
    with pytest.warns(
        DeprecationWarning, match=r"nab_provider\.requirements\.declarations"
    ):
        from nab_project.declarations import (
            DependencyDeclaration as OldDependencyDeclaration,
        )

    assert OldDependencyDeclaration is DependencyDeclaration


def test_deprecated_lockfile_import() -> None:
    with pytest.warns(
        DeprecationWarning, match=r"nab_project\.lockfile\.model"
    ) as caught:
        from nab_project.lockfile import TargetLock as OldTargetLock

    assert len(caught) == 1
    assert OldTargetLock is TargetLock


@pytest.mark.parametrize("name", ["unknown", "targetlock"])
def test_unknown_lockfile_attribute(name: str) -> None:
    from nab_project import lockfile

    with pytest.raises(AttributeError):
        getattr(lockfile, name)
