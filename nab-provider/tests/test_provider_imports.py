"""A host can drive the provider without project expansion or marker algebra."""

from __future__ import annotations

import subprocess
import sys

import pytest

from nab_candidates.preference import IncompletePreferenceError, PreferenceScope
from nab_provider.preference import IncompletePreferenceError as LegacyError
from nab_provider.preference import PreferenceScope as LegacyScope

_PROBE = """
import sys

for name in (
    "nab_markersets._markersets",
    "nab_markersets.conversions",
    "nab_markersets.markersets",
    "nab_provider.target",
    "nab_provider.marker_holds",
    "nab_provider.requirements_file",
    "nab_provider.resolver_inputs",
):
    sys.modules[name] = None

from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from nab_provider.provider import Provider
from nab_provider.records import WheelFile
from nab_provider.testing import make_coordinator
from nab_resolver.resolver import Resolver

wheel = WheelFile(
    "demo-1.0-py3-none-any.whl", url="https://index.test/demo.whl", version="1.0",
    requires_python=None, has_metadata=True, upload_time=None,
)
metadata = (
    "Metadata-Version: 2.1\\nName: demo\\nVersion: 1.0\\n"
    "Provides-Extra: speed\\n"
    "Requires-Dist: demo>=1; extra == 'speed'\\n"
    "Requires-Dist: absent; python_version < '2'\\n\\n"
)
port = make_coordinator([wheel], package="demo", metadata_text=metadata)
roots = {
    "demo": SpecifierSet("==1.0").to_range(),
    "demo[speed]": VersionRange.full(),
}
provider = Provider(port, root_requirements=roots, root_extras={("demo", "speed")})
resolver = Resolver(provider, range_type=VersionRange, root_version=Version("0"))
solution = resolver.solve(roots)
assert solution.pins == {"demo": Version("1.0"), "demo[speed]": Version("1.0")}
assert solution.edges == (("demo[speed]", "demo"),)
assert solution.roots == ("demo", "demo[speed]")
"""


def test_solve_without_project_or_marker_algebra() -> None:
    """Resolve real metadata with extras and an environment-gated dependency."""
    subprocess.run(  # noqa: S603 - fixed interpreter and probe
        [sys.executable, "-c", _PROBE], check=True
    )


def test_preference_core_needs_only_the_solver() -> None:
    """Keep the supported preference subset independent of native Python policy."""
    probe = """
import sys

for name in (
    "packaging",
    "nab_markersets",
    "nab_provider.provider",
    "nab_provider.target",
    "nab_provider.marker_holds",
    "nab_provider.yank_candidates",
    "nab_provider.yank_preference",
):
    sys.modules[name] = None

from nab_provider.preference import PreferenceScope, PreferenceSearch
scope = PreferenceScope()
assert scope.fixed == frozenset()
assert scope.live == frozenset()
assert isinstance(hash(scope), int)
assert callable(PreferenceSearch.run)
"""
    subprocess.run(  # noqa: S603 - fixed interpreter and import probe
        [sys.executable, "-c", probe], check=True
    )


def test_released_preference_imports_share_canonical_keys_and_errors() -> None:
    scopes = {LegacyScope(live=frozenset({"dep"})): "already checked"}
    assert scopes[PreferenceScope(live=frozenset({"dep"}))] == "already checked"

    failure = IncompletePreferenceError("unavailable metadata")
    with pytest.raises(LegacyError) as caught:
        raise failure
    assert caught.value is failure
