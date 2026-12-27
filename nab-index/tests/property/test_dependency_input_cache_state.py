"""Check the disk cache against a model across writes and removals."""

from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from nab_index._compat import override
from nab_index.cache import dependency_inputs

from .settings import PROPERTY_SETTINGS

pytestmark = pytest.mark.property

ARCHIVES = ("a" * 64, "b" * 64)
DECLARATIONS = ("pyproject.toml", "docs/requirements.txt")


class DependencyInputCache(RuleBasedStateMachine):
    """Model the latest content for each archive and declaration pair."""

    def __init__(self) -> None:
        super().__init__()
        self.directory = TemporaryDirectory()
        self.bucket = Path(self.directory.name) / dependency_inputs.BUCKET
        self.expected: dict[tuple[str, str], str] = {}

    @rule(
        archive=st.sampled_from(ARCHIVES),
        declaration=st.sampled_from(DECLARATIONS),
        content=st.text(max_size=40),
    )
    def write(self, archive: str, declaration: str, content: str) -> None:
        dependency_inputs.write_text(self.bucket, archive, declaration, content)
        self.expected[archive, declaration] = content

    @rule(archive=st.sampled_from(ARCHIVES))
    def remove_archive(self, archive: str) -> None:
        for entry in (self.bucket / archive).glob("*.json"):
            entry.unlink()

        for declaration in DECLARATIONS:
            self.expected.pop((archive, declaration), None)

    @invariant()
    def reads_match_latest_writes(self) -> None:
        for archive in ARCHIVES:
            for declaration in DECLARATIONS:
                assert dependency_inputs.read_text(
                    self.bucket, archive, declaration
                ) == self.expected.get((archive, declaration))

    @override
    def teardown(self) -> None:
        self.directory.cleanup()


TestDependencyInputCache = DependencyInputCache.TestCase
TestDependencyInputCache.settings = PROPERTY_SETTINGS
