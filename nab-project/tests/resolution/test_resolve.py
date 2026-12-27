"""Exercise resolve_for_targets with project declarations and caller settings.

The host supplies the settings in ResolveInputs and expands the matrix. These
tests put dependencies and build requirements in the project file.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, NamedTuple, NoReturn
from unittest.mock import patch

import httpx
import pytest
import respx
from packaging.markers import Marker, default_environment
from packaging.pylock import Pylock
from packaging.ranges import VersionRange
from packaging.requirements import Requirement
from packaging.version import Version

from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.http.transport import AsyncHttpTransport
from nab_project._resolve import engine
from nab_project._resolve.engine import (
    _augment_resolution_error,
    _failed_terms,
    _ResolveObserver,
)
from nab_project.conflicts import (
    ConflictKind,
    ConflictMember,
    ConflictPolicy,
    ConflictSelectionError,
    ConflictSet,
)
from nab_project.fetch.coordinator import DEFAULT_MAX_CONCURRENCY, FetchCoordinator
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.model import LocalPin, LockInput, PinShape
from nab_project.lockfile.pylock import build_pylock
from nab_project.project_input.group_conflicts import (
    _find_group_conflicts,
    check_group_disjointness,
)
from nab_project.project_input.plan import (
    ProjectPlan,
    ResolveFork,
    _extra_requirements,
    _group_requirements,
    _group_requirements_by_group,
    _ProjectTables,
    inputs_for_build_requirements,
    plan_project_inputs,
)
from nab_project.project_input.pyproject import (
    dependency_groups,
    project_name,
    project_optional_dependencies,
)
from nab_project.resolve import (
    ResolveBatch,
    ResolveResult,
    build_lock_input,
    resolve_for_targets,
    resolve_with_coordinator,
)
from nab_project.toml_io import load_path, loads
from nab_provider.errors import ConfigError, HttpError
from nab_provider.fetch_port import RangeMetadataResult, RangeOutcome
from nab_provider.index.config import IndexConfig
from nab_provider.index.files import SdistFile, WheelFile
from nab_provider.metadata import WheelMetadata
from nab_provider.overrides import IndexOverride, PackageOverride
from nab_provider.provider import BuildPolicy, DistPolicy, Provider, ResolutionStrategy
from nab_provider.requirements.expand import expand_extra_requirements
from nab_provider.requirements.inputs import build_resolver_inputs
from nab_provider.requirements.project import InvalidProjectRequirementError
from nab_provider.sources.model import LocalSource
from nab_provider.sources.vcs_admission import UnsupportedVcsError, VcsConfig, VcsPolicy
from nab_provider.targets.environment import marker_environment
from nab_provider.targets.markers import dependency_marker_holds
from nab_provider.targets.matrix import (
    Matrix,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import FakeFetchPort, make_metadata, make_sdist, make_wheel
from nab_resolver.diagnostics import error_message
from nab_resolver.errors import (
    ResolutionError,
    ResolutionInvariantError,
    ResolutionLimitError,
    ResolutionStalledError,
    ResolutionTerminatedError,
)
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility, IncompatibilityCause, Term
from nab_test_support.coordinator import make_coordinator

from ..data.backends.wheels import make_installable_wheel
from ..yanked_releases import make_release_coordinator

if TYPE_CHECKING:
    from collections.abc import (
        Callable,
        Collection,
        Generator,
        Iterator,
        Mapping,
        Sequence,
    )
    from contextlib import AbstractContextManager

    from typing_extensions import TypedDict, Unpack

    from nab_project.resolve import ProgressSink
    from nab_resolver.types import RootRequirement

    class _ResolveOptions(TypedDict, total=False, closed=True):
        inputs: ResolveInputs
        groups: Sequence[str]
        extras: Sequence[str]
        cache_dir: Path
        offline: bool
        build_requirements: bool
        project_document: Mapping[str, object]
        resolution_strategy: ResolutionStrategy | None
        progress: ProgressSink
        max_concurrency: int


class _NoIndexTransport:
    """Refuse unexpected index access and count closes for this resolve only."""

    def __init__(self) -> None:
        self.close_calls = 0

    async def get(self, url: str, *, headers: dict[str, str] | None = None) -> NoReturn:
        msg = f"unexpected index request to {url}"
        raise AssertionError(msg)

    async def aclose(self) -> None:
        self.close_calls += 1


_FORTY = "0123456789abcdef0123456789abcdef01234567"

# The one repo prefix and scheme the VCS tests admit.
_GITHUB_HTTPS = VcsConfig(
    policy=VcsPolicy.ALLOW,
    allowed_schemes=frozenset({"git+https"}),
    allowed_repos=("https://github.com/",),
)


def _resolved(
    path: Path,
    transport: AsyncHttpTransport | ResolveBatch | None = None,
    *,
    python_version: str | None = None,
    targets: Sequence[ResolveTarget] | None = None,
    **options: Unpack[_ResolveOptions],
) -> ResolveResult:
    """Resolve for the requested targets or the host and surface a failed target."""
    if targets is None:
        targets = (
            ResolveTarget.for_host()
            if python_version is None
            else ResolveTarget.for_host_python(python_version),
        )
    elif python_version is not None:
        msg = "pass either explicit targets or a host Python version"
        raise TypeError(msg)

    if transport is None:
        transport = _NoIndexTransport()

    result = resolve_for_targets(path, transport, targets=targets, **options)
    result.raise_for_failure()
    return result


@contextmanager
def _use_fetch_port(port: FakeFetchPort) -> Generator[None, None, None]:
    """Give the project resolver a prepared index while it owns the resolve."""
    with patch("nab_project.resolve.FetchCoordinator", return_value=nullcontext(port)):
        yield


def _resolve_failure(project: Path, coordinator: FakeFetchPort) -> ResolutionError:
    with _use_fetch_port(coordinator), pytest.raises(ResolutionError) as info:
        _resolved(project, python_version="3.12.0")

    return info.value


@contextmanager
def _refused_before_search(
    error: type[ConfigError], match: str
) -> Generator[None, None, None]:
    """The project must reject this selection before it invokes the engine."""
    with (
        patch("nab_project.resolve.resolve_with_coordinator") as search,
        pytest.raises(error, match=match),
    ):
        yield

    search.assert_not_called()


def _wheel_listing(name: str, *versions: str, stale: bool = False) -> httpx.Response:
    """Advertise a metadata sidecar for each wheel on a Simple API page."""
    return httpx.Response(
        200,
        headers={"Cache-Control": "max-age=0"} if stale else None,
        json={
            "meta": {"api-version": "1.0"},
            "name": name,
            "files": [
                {
                    "filename": f"{name}-{version}-py3-none-any.whl",
                    "url": f"https://files.example.com/{name}-{version}-py3-none-any.whl",
                    "core-metadata": True,
                }
                for version in versions
            ],
        },
    )


def _serve_metadata(
    respx_mock: respx.MockRouter, name: str, version: str, *, requires: str = ""
) -> respx.Route:
    url = f"https://files.example.com/{name}-{version}-py3-none-any.whl.metadata"
    return respx_mock.get(url).respond(
        text=f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n{requires}"
    )


def _serve_wheel(
    respx_mock: respx.MockRouter,
    name: str,
    *,
    index: str = "https://pypi.org/simple/",
    requires: str = "",
) -> tuple[respx.Route, respx.Route]:
    """Serve one wheel and its metadata from the requested index."""
    listing = respx_mock.get(f"{index}{name}/").mock(
        return_value=_wheel_listing(name, "1.0")
    )
    metadata = _serve_metadata(respx_mock, name, "1.0", requires=requires)
    return listing, metadata


def _extras_conflict(
    *names: str, policy: ConflictPolicy = ConflictPolicy.AT_MOST_ONE
) -> ConflictSet:
    """A conflict set over ``names`` as extras, under ``policy``."""
    return ConflictSet(
        tuple(ConflictMember(ConflictKind.EXTRA, name) for name in names), policy
    )


def _groups_conflict(
    *names: str, policy: ConflictPolicy = ConflictPolicy.AT_MOST_ONE
) -> ConflictSet:
    """A conflict set over ``names`` as dependency groups, under ``policy``."""
    return ConflictSet(
        tuple(ConflictMember(ConflictKind.GROUP, name) for name in names), policy
    )


def _index_route(name: str, index: str) -> PackageOverride:
    """A ``[tool.nab.packages.<name>] index`` entry, over the full range."""
    requirement = Requirement(name)
    return PackageOverride(
        requirement=requirement,
        name=name,
        version_range=requirement.specifier.to_range(),
        index=index,
        name_keyed=True,
    )


def _target(environment: dict[str, str]) -> ResolveTarget:
    """A host target whose marker environment is ``environment``.

    The group-disjointness check reads only ``marker_env``, so an overlay
    onto the host names the environment a group's markers evaluate under.
    """
    return ResolveTarget.for_host().with_marker_overrides(environment)


def _pins(result: ResolveResult) -> dict[str, Version]:
    """The pins of a single-environment resolve."""
    return result.target_results[0].pins


def _assert_locked_pins(result: ResolveResult, expected: dict[str, str]) -> None:
    """Check the solver pins and the lock for one environment."""
    (row,) = result.target_results
    lock = row.require_lock()

    assert row.pins == {name: Version(version) for name, version in expected.items()}
    assert {name: pin.version for name, pin in lock.pins.items()} == expected


def _assert_co_selected_pins(result: ResolveResult) -> None:
    """Check both co-selected extras' resolved pins and target locks."""
    expected_pins: dict[tuple[tuple[str, str], ...], dict[str, Version]] = {
        (("extra", "cpu"),): {"base": Version("1.0"), "torch": Version("2.0+cpu")},
        (("extra", "gpu"),): {"base": Version("1.0"), "torch": Version("2.0+gpu")},
    }
    assert len(result.target_results) == len(expected_pins)
    assert {
        tr.target.selection: tr.pins for tr in result.target_results
    } == expected_pins

    for tr in result.target_results:
        lock = tr.require_lock()
        assert {name: pin.version for name, pin in lock.pins.items()} == {
            name: str(version)
            for name, version in expected_pins[tr.target.selection].items()
        }


@pytest.fixture
def scanned_groups(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """Keep the groups in scan order while running the real conflict checks."""
    scans: list[tuple[str, ...]] = []

    def check(
        per_group: Mapping[str, list[Requirement]], targets: Sequence[ResolveTarget]
    ) -> None:
        scans.append(tuple(per_group))
        check_group_disjointness(per_group, targets)

    monkeypatch.setattr(
        "nab_project.project_input.plan.check_group_disjointness", check
    )
    return scans


class _EngineCall(NamedTuple):
    forks: Sequence[ResolveFork]
    result: ResolveResult


def _record_resolves(
    monkeypatch: pytest.MonkeyPatch, *, solve: bool
) -> list[_EngineCall]:
    """Record the forks and result at the boundary between planning and search."""
    calls: list[_EngineCall] = []

    def resolve(
        targets: Sequence[ResolveTarget],
        fork_list: Sequence[ResolveFork],
        constraints: Sequence[Requirement],
        settings: engine.EngineSettings,
        preferences: Mapping[str, Version] | None,
        base_requirements: Sequence[Requirement] | None,
    ) -> ResolveResult:
        if solve:
            result = engine.resolve_with_micro_narrowing(
                targets,
                fork_list,
                constraints,
                settings,
                preferences,
                base_requirements,
            )
        else:
            result = ResolveResult(tuple(targets))

        calls.append(_EngineCall(fork_list, result))
        return result

    monkeypatch.setattr("nab_project.resolve.resolve_with_micro_narrowing", resolve)
    return calls


@pytest.fixture
def planned_resolves(monkeypatch: pytest.MonkeyPatch) -> list[_EngineCall]:
    """Stop after planning when only the engine inputs matter."""
    return _record_resolves(monkeypatch, solve=False)


@pytest.fixture
def completed_resolves(monkeypatch: pytest.MonkeyPatch) -> list[_EngineCall]:
    """Run the solver when the test also checks the pins and lock."""
    return _record_resolves(monkeypatch, solve=True)


def _locked(lock_input: LockInput) -> dict[str, PinShape]:
    """The pins a single-environment lock carries."""
    (lock,) = lock_input.targets.values()
    return dict(lock.pins)


def _tables(path: Path) -> _ProjectTables:
    """The pyproject tables the requirement loaders read."""
    document = load_path(path)
    return _ProjectTables(
        dependencies=[],
        groups=dependency_groups(document),
        optional=project_optional_dependencies(document),
        project_name=project_name(document),
    )


def _build_constraints(
    inputs: ResolveInputs, *, environment: dict[str, str]
) -> dict[str, VersionRange]:
    """The resolver-input ranges ``inputs``'s constraints fold to.

    The parser is shared with the requirement side; ``kind`` is what
    tells the two apart.
    """
    return build_resolver_inputs(
        [Requirement(text) for text in inputs.constraints],
        inputs.vcs,
        environment=environment,
        marker_holds=dependency_marker_holds,
        kind="constraint",
    ).ranges


def _malformed_group_pyproject(tmp_path: Path) -> Path:
    """Two extras and a ``docs`` group whose value is an integer."""
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        '[project]\nname = "x"\nversion = "0"\n'
        "dependencies = []\n"
        "[project.optional-dependencies]\n"
        'cpu = ["foo==1.0"]\n'
        'gpu = ["foo==2.0"]\n'
        "[dependency-groups]\n"
        "docs = 5\n"
    )
    return pyproject


@pytest.fixture
def python_marker_fetch_port() -> FakeFetchPort:
    """Serve leaf dependencies on both sides of the Python 3.12 boundary."""
    return make_release_coordinator(
        (
            (
                "foo",
                "1.0",
                False,
                (
                    'old-leaf; python_full_version < "3.12"',
                    'new-leaf; python_full_version >= "3.12"',
                ),
            ),
            ("legacy", "1.0", False, ()),
            ("newer", "1.0", False, ()),
            ("old-leaf", "1.0", False, ()),
            ("new-leaf", "1.0", False, ()),
        )
    )


@pytest.fixture
def co_selected_fetch_port() -> Iterator[FakeFetchPort]:
    """Serve base and incompatible torch builds for co-selected extras."""
    coordinator = make_coordinator(
        listings={
            "base": _index_wheels("base", "1.0"),
            "torch": _index_wheels("torch", "2.0+cpu", "2.0+gpu"),
        },
        auto_metadata=True,
    )
    with _use_fetch_port(coordinator):
        yield coordinator


@pytest.fixture
def conflict_fetch_port() -> Iterator[FakeFetchPort]:
    """Offer a newer foo so dropping either extra's pin changes the result."""
    coordinator = make_coordinator(
        listings={"foo": _index_wheels("foo", "1.0", "2.0", "3.0")},
        auto_metadata=True,
    )
    with _use_fetch_port(coordinator):
        yield coordinator


@pytest.fixture
def group_conflict_fetch_port() -> Iterator[FakeFetchPort]:
    """Serve root and group dependencies for the group-conflict checks."""
    coordinator = make_coordinator(
        listings={
            "foo": _index_wheels("foo", "1.0", "2.0"),
            "sphinx": _index_wheels("sphinx", "6.0", "7.0"),
            "pytest": _index_wheels("pytest", "7.0", "8.0"),
        },
        auto_metadata=True,
    )
    with _use_fetch_port(coordinator):
        yield coordinator


def test_umbrella_extra_retains_dependency_on_prerelease_python(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text(
        "[project]\n"
        'name = "project-demo"\n'
        'version = "1.0"\n'
        "dependencies = []\n"
        "[project.optional-dependencies]\n"
        'all = [\'project-demo[leaf]; "3.10+local" == python_version and '
        '"3.10+local" > python_full_version\']\n'
        "leaf = ['demo==1.0']\n",
        encoding="utf-8",
    )
    target = ResolveTarget.for_declared(
        python_version="3.10",
        python_full_version="3.10.0.dev0",
        spec=PlatformSpec("linux_x86_64"),
    )
    coordinator = make_coordinator(
        listings={"demo": _index_wheels("demo", "1.0")}, auto_metadata=True
    )

    with _use_fetch_port(coordinator):
        result = _resolved(path, extras=("all",), targets=(target,))

    assert _pins(result) == {"demo": Version("1.0")}

    lock = build_pylock(build_lock_input(result, extras=("all",)))
    selected = lock.select(
        environment=marker_environment(target.marker_env),
        extras={"all"},
        dependency_groups=(),
    )

    assert {str(pkg.name): str(pkg.version) for pkg, _ in selected} == {"demo": "1.0"}


class TestSpecificModeConflictValidation:
    """Conflict handling in specific mode: direct co-selection forks, an
    umbrella that reaches two members without selecting either fails fast."""

    def test_co_selecting_conflicting_extras_forks(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """Two directly co-selected conflicting extras fork, matrix or not."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["numpy==2.1.2"]\n'
            'gpu = ["numpy==2.0.0"]\n'
        )

        _resolved(
            pyproject,
            extras=("cpu", "gpu"),
            python_version="3.12.0",
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
        )

        (call,) = planned_resolves
        forks = call.forks
        assert {f.selection for f in forks} == {
            (("extra", "cpu"),),
            (("extra", "gpu"),),
        }
        by_selection = {f.selection: f.requirements for f in forks}
        assert [str(r) for r in by_selection[(("extra", "cpu"),)]] == ["numpy==2.1.2"]
        assert [str(r) for r in by_selection[(("extra", "gpu"),)]] == ["numpy==2.0.0"]

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_single_extra_under_conflict_resolves(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
        )

        result = _resolved(
            pyproject,
            extras=("cpu",),
            python_version="3.12.0",
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
        )

        assert _pins(result) == {"foo": Version("1.0")}

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_unselected_malformed_group_still_resolves(self, tmp_path: Path) -> None:
        """An unselected malformed group does not block extra selection."""
        pyproject = _malformed_group_pyproject(tmp_path)

        result = _resolved(
            pyproject,
            extras=("cpu",),
            python_version="3.12.0",
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
        )

        assert _pins(result) == {"foo": Version("1.0")}

    def test_selected_malformed_group_reports_loader_error(
        self, tmp_path: Path
    ) -> None:
        """Selecting the malformed group reports the group loader's error."""
        pyproject = _malformed_group_pyproject(tmp_path)

        with pytest.raises(InvalidProjectRequirementError, match="not a sequence type"):
            _resolved(
                pyproject,
                groups=("docs",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
            )

    def test_direct_co_selection_forks_and_locks(self, tmp_path: Path) -> None:
        """A real specific-mode co-selection resolves to two forks, each
        pinning its own member's version under a distinct selection."""
        coordinator = make_coordinator(
            listings={"numpy": _index_wheels("numpy", "2.0.0", "2.1.2")},
            auto_metadata=True,
        )
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
            "[project.optional-dependencies]\n"
            'cpu = ["numpy==2.1.2"]\n'
            'gpu = ["numpy==2.0.0"]\n',
            encoding="utf-8",
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                path,
                extras=("cpu", "gpu"),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
            )

        label_for = dict(result.merged_pins()["numpy"])
        assert set(label_for) == {"2.0.0", "2.1.2"}
        assert label_for["2.1.2"].endswith("-extra-cpu")
        assert label_for["2.0.0"].endswith("-extra-gpu")

        # Both forks land in the lock under their own selection.
        lock_input = build_lock_input(
            result,
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
            extras=("cpu", "gpu"),
        )

        assert len(lock_input.targets) == 2

    def test_unknown_conflict_member_raises(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
        )

        with pytest.raises(ConfigError, match="gpuu"):
            _resolved(
                pyproject,
                extras=("cpu",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpuu"),)),
            )

    def test_unknown_group_member_raises(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[dependency-groups]\n"
            'a = ["foo==1.0"]\n'
        )

        with pytest.raises(ConfigError, match="missing"):
            _resolved(
                pyproject,
                groups=("a",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_groups_conflict("a", "missing"),)),
            )

    def test_umbrella_extra_co_selecting_conflict_raises(self, tmp_path: Path) -> None:
        """An umbrella extra self-referencing both members fails fast."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["numpy==2.1.2"]\n'
            'gpu = ["numpy==2.0.0"]\n'
            'all = ["x[cpu]", "x[gpu]"]\n'
        )

        with pytest.raises(ConflictSelectionError, match="cannot be selected together"):
            _resolved(
                pyproject,
                extras=("all",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
            )

    def test_umbrella_group_co_selecting_conflict_raises(self, tmp_path: Path) -> None:
        """A group whose include-group reaches both members fails fast."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[dependency-groups]\n"
            'b22 = ["black==22.0"]\n'
            'b23 = ["black==23.0"]\n'
            'all-tools = [{ include-group = "b22" },'
            ' { include-group = "b23" }]\n'
        )

        with pytest.raises(ConflictSelectionError, match="cannot be selected together"):
            _resolved(
                pyproject,
                groups=("all-tools",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_groups_conflict("b22", "b23"),)),
            )

    def test_umbrella_extra_transitively_co_selecting_conflict_raises(
        self, tmp_path: Path
    ) -> None:
        """A two-hop umbrella reaches both members through an intermediate
        extra.  ``expand_self_extras`` walks the closure, so the
        co-selection check must trip even though ``all`` does not
        directly name cpu or gpu."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["numpy==2.1.2"]\n'
            'gpu = ["numpy==2.0.0"]\n'
            'middle = ["x[cpu]", "x[gpu]"]\n'
            'all = ["x[middle]"]\n'
        )

        with pytest.raises(ConflictSelectionError, match="cannot be selected together"):
            _resolved(
                pyproject,
                extras=("all",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
            )

    def test_umbrella_group_transitively_co_selecting_conflict_raises(
        self, tmp_path: Path
    ) -> None:
        """A two-hop ``include-group`` chain reaches both members.
        ``expand_group_includes`` must follow the chain so the
        co-selection check fires for the umbrella alone."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[dependency-groups]\n"
            'b22 = ["black==22.0"]\n'
            'b23 = ["black==23.0"]\n'
            'middle = [{ include-group = "b22" },'
            ' { include-group = "b23" }]\n'
            'all-tools = [{ include-group = "middle" }]\n'
        )

        with pytest.raises(ConflictSelectionError, match="cannot be selected together"):
            _resolved(
                pyproject,
                groups=("all-tools",),
                python_version="3.12.0",
                inputs=ResolveInputs(conflicts=(_groups_conflict("b22", "b23"),)),
            )

    @pytest.mark.parametrize("partitioned", [False, True])
    def test_group_self_references_check_conflicts_at_patch_boundaries(
        self, tmp_path: Path, partitioned: bool
    ) -> None:
        path = tmp_path / "pyproject.toml"
        gpu = "x[gpu]; python_full_version != '3.12.1'" if partitioned else "x[gpu]"
        path.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            '[project.optional-dependencies]\ncpu = ["cpu-tools"]\ngpu = ["gpu-tools"]\n'
            "[dependency-groups]\n"
            f'test = ["x[cpu]; python_full_version == \'3.12.1\'", "{gpu}"]\n',
            encoding="utf-8",
        )
        targets = [
            ResolveTarget.for_declared(
                python_version="3.12", spec=PlatformSpec("linux_x86_64")
            )
        ]
        inputs = ResolveInputs(
            conflicts=(
                _extras_conflict("cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE),
            )
        )

        if not partitioned:
            with pytest.raises(
                ConflictSelectionError, match="cannot be selected together"
            ):
                plan_project_inputs(path, inputs, targets, groups=("test",))
            return

        (fork,) = plan_project_inputs(path, inputs, targets, groups=("test",)).forks

        assert {requirement.name for requirement in fork.requirements} == {
            "cpu-tools",
            "gpu-tools",
        }

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_umbrella_extra_reaching_one_member_resolves(self, tmp_path: Path) -> None:
        """An umbrella reaching only one member stays satisfiable."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            'accel = ["x[cpu]"]\n'
        )

        result = _resolved(
            pyproject,
            extras=("accel",),
            python_version="3.12.0",
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
        )

        assert _pins(result)["foo"] == Version("1.0")

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_umbrella_extra_disjoint_markers_resolve(self, tmp_path: Path) -> None:
        """Self-refs to both members under disjoint markers do not co-select.

        ``all`` reaches cpu only below 3.10 and gpu only at 3.10+, so on
        Python 3.12 just gpu is active and there is no co-selection. The
        exclusion check must evaluate the self-reference markers in the
        target environment rather than walking every self-reference.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "all = [\n"
            "    \"x[cpu]; python_version < '3.10'\",\n"
            "    \"x[gpu]; python_version >= '3.10'\",\n"
            "]\n"
        )

        result = _resolved(
            pyproject,
            extras=("all",),
            python_version="3.12.0",
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
        )

        assert _pins(result) == {"foo": Version("2.0")}

    @pytest.mark.parametrize(
        ("policy", "message"),
        [
            (ConflictPolicy.EXACTLY_ONE, "exactly one"),
            (ConflictPolicy.AT_LEAST_ONE, "at least one"),
        ],
    )
    def test_specific_mode_requires_an_active_member(
        self, tmp_path: Path, policy: ConflictPolicy, message: str
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            "cpu = []\n"
            "gpu = []\n"
        )

        with _refused_before_search(ConflictSelectionError, message):
            _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(
                    conflicts=(_extras_conflict("cpu", "gpu", policy=policy),)
                ),
            )

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_specific_mode_exactly_one_with_one_member_resolves(
        self, tmp_path: Path
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
        )

        result = _resolved(
            pyproject,
            extras=("cpu",),
            python_version="3.12.0",
            inputs=ResolveInputs(
                conflicts=(
                    _extras_conflict("cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE),
                )
            ),
        )

        assert _pins(result) == {"foo": Version("1.0")}

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_default_groups_satisfy_exactly_one(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[dependency-groups]\n"
            'a = ["foo==1.0"]\n'
            "b = []\n"
        )

        result = _resolved(
            pyproject,
            python_version="3.12.0",
            inputs=ResolveInputs(
                conflicts=(
                    _groups_conflict("a", "b", policy=ConflictPolicy.EXACTLY_ONE),
                ),
                default_groups=("a",),
            ),
        )

        assert _pins(result) == {"foo": Version("1.0")}

    def test_default_groups_deps_are_loaded(self, tmp_path: Path) -> None:
        # ``default-groups`` deps reach the resolver even without ``--groups``.
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[dependency-groups]\n"
            'dev = ["bar==2.0"]\n'
        )

        coordinator = make_coordinator(
            _index_wheels("bar", "1.0", "2.0"), package="bar", auto_metadata=True
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(default_groups=("dev",)),
            )

        assert _pins(result) == {"bar": Version("2.0")}

    def test_default_groups_plus_cli_fork_exclusion(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        # ``default-groups = ["a"]`` plus ``--groups b`` directly selects
        # both members of an at-most-one set, so the resolve forks.
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\nversion = "0"\n'
            "dependencies = []\n"
            "[dependency-groups]\n"
            "a = []\n"
            "b = []\n"
        )

        _resolved(
            pyproject,
            groups=("b",),
            python_version="3.12.0",
            inputs=ResolveInputs(
                conflicts=(_groups_conflict("a", "b"),), default_groups=("a",)
            ),
        )

        (call,) = planned_resolves
        forks = call.forks
        assert {f.selection for f in forks} == {
            (("group", "a"),),
            (("group", "b"),),
        }


def test_revisiting_a_transitive_leaf_can_keep_the_newest_root() -> None:
    port = make_release_coordinator(
        [
            ("app", "1", False, ["shared"]),
            ("worker", "3", False, ["adapter"]),
            ("worker", "2", False, []),
            ("worker", "1", False, []),
            ("adapter", "2", False, ["shared<2"]),
            ("adapter", "1", False, ["missing"]),
            ("shared", "2", False, []),
            ("shared", "1", False, []),
        ]
    )

    result = resolve_with_coordinator(
        port, [ResolveTarget.for_host()], [Requirement("app"), Requirement("worker")]
    )

    assert _pins(result) == {
        "app": Version("1"),
        "worker": Version("3"),
        "adapter": Version("2"),
        "shared": Version("1"),
    }


class _SolverCall(NamedTuple):
    roots: Sequence[RootRequirement[str, Version]]
    constraints: Mapping[str, VersionRange]


@pytest.fixture
def solver_calls(monkeypatch: pytest.MonkeyPatch) -> list[_SolverCall]:
    """Record the project roots and constraints before the solver processes them."""
    calls: list[_SolverCall] = []
    resolve = Resolver[str, Version].resolve

    def record(
        solver: Resolver[str, Version],
        requirements: Sequence[RootRequirement[str, Version]],
        *,
        constraints: Mapping[str, VersionRange],
    ) -> dict[str, Version]:
        calls.append(_SolverCall(requirements, constraints))
        return resolve(solver, requirements, constraints=constraints)

    monkeypatch.setattr(Resolver, "resolve", record)
    return calls


class TestResolvePyproject:
    def test_resolve_uses_the_supplied_document_after_an_edit(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "pyproject.toml"
        document = loads(b'[project]\ndependencies = ["demo==1"]\n')
        path.write_text('[project]\ndependencies = ["demo==2"]\n')
        for version in ("1", "2"):
            wheel = tmp_path / f"demo-{version}-py3-none-any.whl"
            make_installable_wheel(wheel, "demo", version)
        inputs = ResolveInputs(indexes=(IndexConfig("local", tmp_path.as_uri()),))

        original = _resolved(
            path, inputs=inputs, offline=True, project_document=document
        )
        edited = _resolved(path, inputs=inputs, offline=True)

        assert _pins(original) == {"demo": Version("1")}
        assert _pins(edited) == {"demo": Version("2")}

    @pytest.mark.parametrize(("index_name", "version"), [(None, "1"), ("private", "2")])
    def test_resolve_selects_from_the_routed_index(
        self, tmp_path: Path, index_name: str | None, version: str
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text('[project]\ndependencies = ["baz"]\n', encoding="utf-8")
        primary = tmp_path / "primary"
        private = tmp_path / "private"
        for directory, release in ((primary, "1"), (private, "2")):
            directory.mkdir()
            wheel = directory / f"baz-{release}-py3-none-any.whl"
            make_installable_wheel(wheel, "baz", release)

        inputs = ResolveInputs(
            indexes=(
                IndexConfig("primary", primary.as_uri()),
                IndexConfig("private", private.as_uri()),
            ),
            package_overrides=(_index_route("baz", index_name),) if index_name else (),
        )
        result = resolve_for_targets(
            project,
            HttpxAsyncTransport(),
            targets=[ResolveTarget.for_host()],
            inputs=inputs,
            offline=True,
        )

        result.raise_for_failure()
        assert _pins(result) == {"baz": Version(version)}

    def test_arbitrary_equality_dep_rejects_nonmatching_version(
        self, tmp_path: Path, solver_calls: list[_SolverCall]
    ) -> None:
        """A nonmatching ``===`` root reaches the solver and rejects resolution."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\ndependencies = ["foo===custom", "bar>=1.0"]\n',
        )

        coordinator = make_release_coordinator(
            (
                ("foo", "1.0", False, ()),
                ("bar", "1.0", False, ()),
            )
        )

        with _use_fetch_port(coordinator):
            result = resolve_for_targets(
                pyproject,
                _NoIndexTransport(),
                targets=(ResolveTarget.for_host_python("3.12.0"),),
            )

        (call,) = solver_calls
        forwarded = {root.package: root.constraint for root in call.roots}
        assert set(forwarded) == {"foo", "bar"}
        assert forwarded["foo"] == Requirement("foo===custom").specifier.to_range()
        assert Version("1.0") not in forwarded["foo"]

        assert not result.success
        assert _pins(result) == {}
        assert result.target_results[0].lock is None

        with pytest.raises(ResolutionError):
            result.raise_for_failure()

    def test_empty_dependencies(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text("[project]\ndependencies = []\n", encoding="utf-8")

        result = _resolved(pyproject, HttpxAsyncTransport())

        (target,) = result.target_results
        assert target.require_lock().pins == {}
        assert not respx_mock.calls

    def test_passes_constraints_to_resolver(
        self, tmp_path: Path, solver_calls: list[_SolverCall]
    ) -> None:
        """Caller constraints narrow dependencies without adding unused packages."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo>=1.0"]\n')

        coordinator = make_release_coordinator(
            (
                ("foo", "2.0", False, ("bar>=1.0",)),
                ("bar", "1.0", False, ()),
                ("bar", "2.0", False, ()),
            )
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(constraints=("bar<2.0", "skip===custom")),
            )

        (call,) = solver_calls
        constraints = call.constraints
        assert "bar" in constraints
        assert "skip" in constraints
        assert "custom" in constraints["skip"]
        assert Version("1.0") not in constraints["skip"]

        _assert_locked_pins(result, {"foo": "2.0", "bar": "1.0"})

    def test_extras_create_proxy_packages(
        self, tmp_path: Path, solver_calls: list[_SolverCall]
    ) -> None:
        """Extra proxy roots retain base and selected-extra dependencies."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\ndependencies = ["requests[security]>=2.0"]\n',
        )

        coordinator = make_release_coordinator(
            (
                (
                    "requests",
                    "2.0",
                    False,
                    (
                        "base-dep>=1",
                        'extra-dep>=1; extra == "security"',
                        'other-dep; extra == "other"',
                    ),
                ),
                ("base-dep", "1.0", False, ()),
                ("extra-dep", "1.0", False, ()),
                ("other-dep", "1.0", False, ()),
            ),
            {("requests", "2.0", False): ("security", "other")},
        )

        with (
            _use_fetch_port(coordinator),
            patch(
                "nab_project._resolve.engine.Provider", wraps=Provider
            ) as provider_cls,
        ):
            result = _resolved(pyproject, python_version="3.12.0")

        (call,) = solver_calls
        requirements = {root.package for root in call.roots}
        assert "requests" in requirements
        assert "requests[security]" in requirements
        provider_kwargs = provider_cls.call_args.kwargs
        assert ("requests", "security") in provider_kwargs["root_extras"]

        _assert_locked_pins(
            result, {"requests": "2.0", "base-dep": "1.0", "extra-dep": "1.0"}
        )

    @pytest.mark.parametrize(
        ("platform", "dependency"),
        [("linux_x86_64", "linux-only"), ("windows_amd64", "windows-only")],
    )
    def test_root_markers_select_the_targets_dependencies(
        self, tmp_path: Path, platform: str, dependency: str
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\ndependencies = ["foo", '
            "\"windows-only; sys_platform == 'win32'\", "
            "\"linux-only; sys_platform == 'linux'\"]\n"
        )
        target = ResolveTarget.for_declared(
            python_version="3.12",
            spec=PlatformSpec(platform),
            python_full_version="3.12.0",
        )
        coordinator = make_coordinator(
            listings={
                name: _index_wheels(name, "1.0")
                for name in ("foo", "linux-only", "windows-only")
            },
            auto_metadata=True,
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                project,
                inputs=ResolveInputs(build_policy=BuildPolicy.NEVER),
                targets=(target,),
            )

        assert _pins(result) == {"foo": Version("1.0"), dependency: Version("1.0")}

    def test_python_version_overlay_keeps_full_version_gated_dep(
        self,
        tmp_path: Path,
        python_marker_fetch_port: FakeFetchPort,
        solver_calls: list[_SolverCall],
    ) -> None:
        """Root and transitive full-version markers follow the target Python."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\n"
            "dependencies = ["
            '"foo", "legacy; python_full_version < \'3.10\'"]\n'
        )

        with _use_fetch_port(python_marker_fetch_port):
            result = _resolved(
                pyproject,
                inputs=ResolveInputs(build_policy=BuildPolicy.NEVER),
                python_version="3.8",
            )

        (call,) = solver_calls
        requirements = {root.package for root in call.roots}
        assert "foo" in requirements
        assert "legacy" in requirements

        _assert_locked_pins(result, {"foo": "1.0", "legacy": "1.0", "old-leaf": "1.0"})

    def test_root_marker_uses_effective_python(
        self,
        tmp_path: Path,
        python_marker_fetch_port: FakeFetchPort,
        solver_calls: list[_SolverCall],
    ) -> None:
        """Root and transitive markers use the requested Python version."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\ndependencies = ["foo", "newer; python_version >= \'3.12\'"]\n',
        )

        with _use_fetch_port(python_marker_fetch_port):
            result = _resolved(pyproject, python_version="3.10.0")

        (call,) = solver_calls
        requirements = {root.package for root in call.roots}
        assert "newer" not in requirements

        _assert_locked_pins(result, {"foo": "1.0", "old-leaf": "1.0"})

    def test_the_constraints_reach_the_resolver(
        self, tmp_path: Path, solver_calls: list[_SolverCall]
    ) -> None:
        """Caller constraints apply without [tool.nab] configuration."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n')

        coordinator = make_release_coordinator(
            (
                ("foo", "2.0", False, ("urllib3>=1.0",)),
                ("urllib3", "1.0", False, ()),
                ("urllib3", "2.0", False, ()),
            )
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                pyproject,
                inputs=ResolveInputs(constraints=("urllib3<2",)),
                python_version="3.12.0",
            )

        (call,) = solver_calls
        assert "urllib3" in call.constraints

        _assert_locked_pins(result, {"foo": "2.0", "urllib3": "1.0"})

    @pytest.mark.parametrize(
        ("configured", "override", "direct", "transitive"),
        [
            (None, None, "2", "2"),
            (ResolutionStrategy.LOWEST, None, "1", "1"),
            (ResolutionStrategy.LOWEST_DIRECT, None, "1", "2"),
            (ResolutionStrategy.LOWEST, ResolutionStrategy.HIGHEST, "2", "2"),
        ],
        ids=["default", "lowest", "lowest-direct", "explicit-highest"],
    )
    def test_resolution_strategy_selects_direct_and_transitive_releases(
        self,
        tmp_path: Path,
        configured: ResolutionStrategy | None,
        override: ResolutionStrategy | None,
        direct: str,
        transitive: str,
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text('[project]\ndependencies = ["foo"]\n')
        inputs = (
            ResolveInputs()
            if configured is None
            else ResolveInputs(resolution=configured)
        )
        coordinator = make_release_coordinator(
            [
                ("foo", "1", False, ("leaf",)),
                ("foo", "2", False, ("leaf",)),
                ("leaf", "1", False, ()),
                ("leaf", "2", False, ()),
            ]
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                project,
                python_version="3.12.0",
                inputs=inputs,
                resolution_strategy=override,
            )

        assert _pins(result) == {"foo": Version(direct), "leaf": Version(transitive)}

    def test_extras_excluded_from_direct_packages(self, tmp_path: Path) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\ndependencies = ["requests[security]>=2.0", "foo"]\n'
        )
        coordinator = make_release_coordinator(
            [("requests", "2.0", False, ()), ("foo", "1.0", False, ())],
            {("requests", "2.0", False): ("security",)},
        )

        with (
            _use_fetch_port(coordinator),
            patch("nab_project._resolve.engine.Provider", wraps=Provider) as provider,
        ):
            result = _resolved(project, python_version="3.12.0")

        assert _pins(result) == {"requests": Version("2.0"), "foo": Version("1.0")}
        assert provider.call_args.kwargs["direct_packages"] == {"requests", "foo"}

    @pytest.mark.parametrize("defaults", [(), ("dev",)])
    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_selected_groups_preserve_configured_defaults(
        self, tmp_path: Path, defaults: tuple[str, ...]
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\ndependencies = ["foo>=1"]\n[dependency-groups]\ndev = []\ntest = []\n'
        )
        inputs = ResolveInputs(default_groups=defaults)

        result = _resolved(
            project, python_version="3.12.0", groups=("test",), inputs=inputs
        )
        lock = build_lock_input(result, inputs=inputs, dependency_groups=("test",))

        assert lock.dependency_groups == ("test",)
        assert lock.default_groups == defaults


class TestResolveUniversalPyproject:
    def test_shared_group_requirements_are_independent_between_forks(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname = "app"\nversion = "1"\n'
            "[project.optional-dependencies]\ncpu = []\ngpu = []\n"
            '[dependency-groups]\ndev = ["demo[extra]>=2"]\n',
            encoding="utf-8",
        )
        target = ResolveTarget.for_declared(
            python_version="3.12", spec=PlatformSpec("linux_x86_64")
        )
        inputs = ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),))
        first, second = plan_project_inputs(
            path, inputs, [target], extras=("cpu", "gpu"), groups=("dev",)
        ).forks
        assert first.contexts is not None

        (root,) = first.requirements
        root.extras.add("new")
        root.specifier.prereleases = True

        (context_root,) = first.contexts.selectors[("group", "dev")]
        (other_root,) = second.requirements
        for requirement in (context_root, other_root):
            assert requirement.extras == {"extra"}
            assert not requirement.specifier.prereleases

    def test_dispatches_to_universal_resolver(
        self,
        planned_resolves: list[_EngineCall],
        tmp_path: Path,
    ) -> None:
        """Forward every expanded matrix target and return the engine result."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n')

        result = _resolved(
            pyproject,
            inputs=ResolveInputs(build_policy=BuildPolicy.NEVER),
            targets=Matrix(
                python=">=3.11,<3.13",
                platforms=(
                    PlatformSpec("linux_x86_64"),
                    PlatformSpec("macos_arm64"),
                ),
            ).expand(),
        )

        (call,) = planned_resolves
        assert result is call.result
        assert [t.label for t in result.targets] == [
            "py312-linux_x86_64",
            "py312-macos_arm64",
            "py311-linux_x86_64",
            "py311-macos_arm64",
        ]

        (fork,) = call.forks
        assert fork.selection == ()
        assert [str(r) for r in fork.requirements] == ["foo"]

    def test_passes_python_patches_when_set(
        self,
        planned_resolves: list[_EngineCall],
        tmp_path: Path,
    ) -> None:
        """Keep the Python patch level supplied for each matrix target."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n')

        _resolved(
            pyproject,
            inputs=ResolveInputs(build_policy=BuildPolicy.NEVER),
            targets=Matrix(
                python=">=3.11,<3.13",
                platforms=(PlatformSpec("linux_x86_64"),),
                python_patches={"3.11": "3.11.4"},
            ).expand(),
        )

        (call,) = planned_resolves
        assert [t.python_full_version for t in call.result.targets] == [
            "3.12.0",
            "3.11.4",
        ]

    def test_explicit_targets_reach_the_engine(
        self,
        planned_resolves: list[_EngineCall],
        tmp_path: Path,
    ) -> None:
        """Preserve the order of the caller's explicit targets."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n')
        declared = Matrix(
            python=">=3.12,<3.14",
            platforms=(PlatformSpec("linux_x86_64"),),
            python_order="asc",
        ).expand()

        _resolved(pyproject, targets=declared, inputs=ResolveInputs())

        (call,) = planned_resolves
        assert [t.label for t in call.result.targets] == [
            "py312-linux_x86_64",
            "py313-linux_x86_64",
        ]

    @pytest.mark.usefixtures("co_selected_fetch_port")
    def test_co_selected_members_build_multiple_forks(
        self, completed_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """Two co-selected conflicting extras fork into two resolves."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
        )

        result = _resolved(
            pyproject,
            extras=["cpu", "gpu"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = completed_resolves
        forks = call.forks
        assert {f.selection for f in forks} == {
            (("extra", "cpu"),),
            (("extra", "gpu"),),
        }
        by_selection = {f.selection: f.requirements for f in forks}
        assert [str(r) for r in by_selection[(("extra", "cpu"),)]] == [
            "base",
            "torch==2.0+cpu",
        ]
        assert [str(r) for r in by_selection[(("extra", "gpu"),)]] == [
            "base",
            "torch==2.0+gpu",
        ]

        _assert_co_selected_pins(result)

    def test_fork_selects_on_its_own_member_too(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """A fork's lock records its own member among its selections.

        ``shared`` is required by the conflicting ``cpu`` extra and by the
        non-conflicting ``docs`` extra, so the cpu fork has to attribute it
        to both or the lock names only ``docs``.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["shared", "cpu-only"]\n'
            'gpu = ["gpu-only"]\n'
            'docs = ["shared", "sphinx"]\n'
        )

        _resolved(
            pyproject,
            extras=["cpu", "gpu", "docs"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = planned_resolves
        forks = call.forks
        cpu = next(f for f in forks if f.selection == (("extra", "cpu"),))
        assert cpu.contexts is not None
        selectors = {
            member: [str(r) for r in reqs]
            for member, reqs in cpu.contexts.selectors.items()
        }
        assert selectors == {
            ("extra", "cpu"): ["shared", "cpu-only"],
            ("extra", "docs"): ["shared", "sphinx"],
        }

    @pytest.mark.parametrize(
        ("policy", "message"),
        [
            pytest.param(ConflictPolicy.EXACTLY_ONE, "exactly one", id="exactly-one"),
            pytest.param(
                ConflictPolicy.AT_LEAST_ONE, "at least one", id="at-least-one"
            ),
        ],
    )
    def test_missing_required_conflict_member_refuses_before_fetching(
        self,
        tmp_path: Path,
        policy: ConflictPolicy,
        message: str,
        respx_mock: respx.MockRouter,
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n',
            encoding="utf-8",
        )

        with pytest.raises(ConflictSelectionError, match=message):
            _resolved(
                pyproject,
                HttpxAsyncTransport(),
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu", policy=policy),),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

        assert not respx_mock.calls

    def test_at_most_one_empty_does_not_raise(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """An at-most-one set with no member selected is fine."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
        )

        _resolved(
            pyproject,
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = planned_resolves
        (fork,) = call.forks
        assert fork.selection == ()

    @pytest.mark.usefixtures("co_selected_fetch_port")
    def test_co_selection_does_not_raise_minimum(
        self, completed_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """Co-selecting an exactly-one set forks rather than raising."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
        )

        result = _resolved(
            pyproject,
            extras=["cpu", "gpu"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(
                    _extras_conflict("cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE),
                ),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = completed_resolves
        assert len(call.forks) == 2

        _assert_co_selected_pins(result)

    def test_marker_gated_member_unreachable_on_a_tuple_raises(
        self, tmp_path: Path
    ) -> None:
        """A require-one member reachable only on a win32-gated tuple
        leaves the non-win32 tuple with no member, so the resolve raises."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "myproj"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            "all = ['myproj[gpu]; sys_platform == \"win32\"']\n"
            'gpu = ["cupy"]\n'
            'cpu = ["numpy"]\n'
        )

        with _refused_before_search(ConflictSelectionError, "exactly one"):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(
                        _extras_conflict(
                            "cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE
                        ),
                    ),
                ),
                targets=Matrix(
                    python="==3.11",
                    platforms=(
                        PlatformSpec("linux_x86_64"),
                        PlatformSpec("windows_amd64"),
                    ),
                ).expand(),
            )

    def test_marker_gated_member_reachable_on_every_tuple_passes(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """A self reference whose marker holds on every tuple keeps the
        require-one set satisfied, so the resolve proceeds."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "myproj"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            "all = [\"myproj[gpu]; python_version >= '3.0'\"]\n"
            'gpu = ["cupy"]\n'
            'cpu = ["numpy"]\n'
        )

        _resolved(
            pyproject,
            extras=["all"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(
                    _extras_conflict("cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE),
                ),
            ),
            targets=Matrix(
                python="==3.11",
                platforms=(
                    PlatformSpec("linux_x86_64"),
                    PlatformSpec("windows_amd64"),
                ),
            ).expand(),
        )

        assert len(planned_resolves) == 1

    def test_repeated_active_groups_check_once(
        self,
        scanned_groups: list[tuple[str, ...]],
        tmp_path: Path,
    ) -> None:
        """Forks sharing the same multi-group active set check disjointness once."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
            "[dependency-groups]\n"
            'dev = ["pytest"]\n'
            'lint = ["ruff"]\n',
            encoding="utf-8",
        )

        plan_project_inputs(
            pyproject,
            extras=["cpu", "gpu"],
            groups=["dev", "lint"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        assert scanned_groups == [("dev", "lint")]

    def test_distinct_active_groups_check_each(
        self,
        scanned_groups: list[tuple[str, ...]],
        tmp_path: Path,
    ) -> None:
        """Group-conflict forks carry different group sets, so each is scanned."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'dev = ["pytest"]\n'
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n',
            encoding="utf-8",
        )

        plan_project_inputs(
            pyproject,
            groups=["dev", "cpu", "gpu"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_groups_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        assert scanned_groups == [("dev", "cpu"), ("dev", "gpu")]

    def test_conflict_in_a_later_fork_raises(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        """A pair that conflicts only in the second fork raises before the resolve."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'dev = ["pkg>=2"]\n'
            'cpu = ["other"]\n'
            'gpu = ["pkg<1"]\n',
            encoding="utf-8",
        )

        with pytest.raises(ResolutionError) as info:
            _resolved(
                pyproject,
                HttpxAsyncTransport(),
                groups=["dev", "cpu", "gpu"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_groups_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

        assert not respx_mock.calls

        assert str(info.value) == (
            "Dependency groups 'dev' and 'gpu' conflict on 'pkg': "
            "group 'dev' requires pkg>=2 but group 'gpu' requires pkg<1."
        )

    def test_conflict_in_the_last_of_four_forks_raises(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        """Two conflict sets fork four ways, and the last fork's conflict raises."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'cpu = ["other"]\n'
            'gpu = ["pkg>=2"]\n'
            'test = ["thing"]\n'
            'docs = ["pkg<1"]\n',
            encoding="utf-8",
        )

        with pytest.raises(ResolutionError) as info:
            _resolved(
                pyproject,
                HttpxAsyncTransport(),
                groups=["cpu", "gpu", "test", "docs"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(
                        _groups_conflict("cpu", "gpu"),
                        _groups_conflict("test", "docs"),
                    ),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

        assert not respx_mock.calls

        assert str(info.value) == (
            "Dependency groups 'docs' and 'gpu' conflict on 'pkg': "
            "group 'docs' requires pkg<1 but group 'gpu' requires pkg>=2."
        )

    def test_umbrella_extra_co_selecting_conflict_raises(self, tmp_path: Path) -> None:
        """An umbrella extra forcing both members cannot fork, so it raises."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
            'all = ["x[cpu]", "x[gpu]"]\n'
        )

        with _refused_before_search(
            ConflictSelectionError, "cannot be selected together"
        ):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_umbrella_group_co_selecting_conflict_raises(self, tmp_path: Path) -> None:
        """A group whose includes force both members raises, never forks."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'b22 = ["black==22.0"]\n'
            'b23 = ["black==23.0"]\n'
            'all-tools = [{ include-group = "b22" },'
            ' { include-group = "b23" }]\n'
        )

        with _refused_before_search(
            ConflictSelectionError, "cannot be selected together"
        ):
            _resolved(
                pyproject,
                groups=["all-tools"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_groups_conflict("b22", "b23"),),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_universal_umbrella_extra_transitively_co_selects_conflict_raises(
        self, tmp_path: Path
    ) -> None:
        """The two-hop transitive case in universal mode.  No fork can
        separate cpu and gpu when both flow from one umbrella, so the
        resolve is refused before any tuple runs."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
            'middle = ["x[cpu]", "x[gpu]"]\n'
            'all = ["x[middle]"]\n'
        )

        with _refused_before_search(
            ConflictSelectionError, "cannot be selected together"
        ):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_umbrella_extra_disjoint_markers_resolve(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """Self-refs to both members under disjoint markers do not co-select.

        ``all`` reaches cpu only below 3.10 and gpu only at 3.10+, so no
        single tuple activates both. The exclusion check runs per tuple
        against each tuple's environment, so the resolve proceeds.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "all = [\n"
            "    \"x[cpu]; python_version < '3.10'\",\n"
            "    \"x[gpu]; python_version >= '3.10'\",\n"
            "]\n"
        )

        _resolved(
            pyproject,
            extras=["all"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python=">=3.9,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        assert len(planned_resolves) == 1

    def test_umbrella_extra_co_selecting_on_one_tuple_raises(
        self, tmp_path: Path
    ) -> None:
        """Overlapping self-ref markers co-activate both members on a tuple.

        ``all`` reaches cpu at 3.10+ and gpu at every version, so the 3.11
        tuple activates both. The per-tuple exclusion check must refuse the
        resolve even though the 3.9 tuple reaches only gpu.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "all = [\n"
            "    \"x[cpu]; python_version >= '3.10'\",\n"
            '    "x[gpu]",\n'
            "]\n"
        )

        with _refused_before_search(
            ConflictSelectionError, "cannot be selected together"
        ):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python=">=3.9,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_umbrella_extra_co_selecting_above_a_micro_boundary_raises(
        self, tmp_path: Path
    ) -> None:
        """A self-ref conditioned on a micro of the tuple's minor still refuses.

        ``all`` reaches cpu everywhere and gpu from 3.10.4 up, so every real
        3.10.4+ interpreter activates both. The tuple's synthesized 3.10.0
        answers the condition false, so the check splits the minor before it
        reads the clause.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "all = [\n"
            '    "x[cpu]",\n'
            "    \"x[gpu]; python_full_version >= '3.10.4'\",\n"
            "]\n"
        )

        with _refused_before_search(
            ConflictSelectionError, "cannot be selected together"
        ):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python="==3.10", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_require_one_member_lost_above_a_micro_boundary_raises(
        self, tmp_path: Path
    ) -> None:
        """An exactly-one member reachable only below a micro leaves the
        slice above it with no member, so the resolve is refused."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "all = [\"x[cpu]; python_full_version < '3.10.4'\"]\n"
        )

        with _refused_before_search(ConflictSelectionError, "exactly one"):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(
                        _extras_conflict(
                            "cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE
                        ),
                    ),
                ),
                targets=Matrix(
                    python="==3.10", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_umbrella_extra_disjoint_micro_markers_resolve(
        self, tmp_path: Path, completed_resolves: list[_EngineCall]
    ) -> None:
        """Disjoint self-references select one conflicting extra per micro slice."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "all = [\n"
            "    \"x[cpu]; python_full_version < '3.10.4'\",\n"
            "    \"x[gpu]; python_full_version >= '3.10.4'\",\n"
            "]\n"
        )
        coordinator = make_coordinator(
            listings={
                "base": _index_wheels("base", "1.0"),
                "foo": _index_wheels("foo", "1.0", "2.0"),
            },
            auto_metadata=True,
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python="==3.10", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

        assert len(completed_resolves) == 1

        expected_pins = {
            "3.10.0": {"base": Version("1.0"), "foo": Version("1.0")},
            "3.10.4.dev0": {"base": Version("1.0")},
            "3.10.4": {"base": Version("1.0"), "foo": Version("2.0")},
        }
        assert len(result.target_results) == 3
        assert {
            tr.target.marker_env["python_full_version"]: tr.pins
            for tr in result.target_results
        } == expected_pins

        for tr in result.target_results:
            lock = tr.require_lock()
            expected = expected_pins[tr.target.marker_env["python_full_version"]]
            assert {name: pin.version for name, pin in lock.pins.items()} == {
                name: str(version) for name, version in expected.items()
            }

    @pytest.mark.parametrize("comparison", ["in '3.7.1 3.7.2'", "< '3.7.*'"])
    def test_unreachable_marker_does_not_split_the_target(
        self,
        planned_resolves: list[_EngineCall],
        tmp_path: Path,
        comparison: str,
    ) -> None:
        """An unreachable Python 3.7 reference need not partition Python 3.10."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            f'legacy = ["x[gpu]; python_full_version {comparison}"]\n'
            "all = [\n"
            '    "x[cpu]",\n'
            "    \"x[legacy]; python_version < '3.8'\",\n"
            "]\n"
        )

        _resolved(
            pyproject,
            extras=["all"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.10", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        assert len(planned_resolves) == 1

    def test_untileable_self_ref_marker_keeps_the_other_boundaries(
        self, tmp_path: Path
    ) -> None:
        """Skipping an untileable marker leaves the cuts the rest make.

        gpu is still reached from 3.10.4 up alongside cpu, so the refusal
        stands with legacy's untileable marker in the same closure.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["foo==1.0"]\n'
            'gpu = ["foo==2.0"]\n'
            "legacy = [\"x[gpu]; python_full_version in '3.7.1 3.7.2'\"]\n"
            "all = [\n"
            '    "x[cpu]",\n'
            "    \"x[legacy]; python_version < '3.8'\",\n"
            "    \"x[gpu]; python_full_version >= '3.10.4'\",\n"
            "]\n"
        )

        with _refused_before_search(
            ConflictSelectionError, "cannot be selected together"
        ):
            _resolved(
                pyproject,
                extras=["all"],
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpu"),),
                ),
                targets=Matrix(
                    python="==3.10", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_umbrella_extra_reaching_one_member_single_fork(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """An umbrella reaching one member yields one fork with its deps."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
            'gpu = ["torch==2.0+gpu"]\n'
            'accel = ["x[cpu]"]\n'
        )

        _resolved(
            pyproject,
            extras=["accel"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_extras_conflict("cpu", "gpu"),),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = planned_resolves
        (fork,) = call.forks
        assert fork.selection == ()
        rendered = [str(r) for r in fork.requirements]
        assert "torch==2.0+cpu" in rendered
        assert "torch==2.0+gpu" not in rendered

    def test_unknown_conflict_member_raises(self, tmp_path: Path) -> None:
        """A conflict member naming an undeclared extra raises ConfigError."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[project.optional-dependencies]\n"
            'cpu = ["torch==2.0+cpu"]\n'
        )

        with _refused_before_search(ConfigError, "gpuu"):
            _resolved(
                pyproject,
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    conflicts=(_extras_conflict("cpu", "gpuu"),),
                ),
                targets=Matrix(
                    python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
                ).expand(),
            )

    def test_default_groups_satisfy_exactly_one(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        # ``default-groups`` activates ``a`` on every default install, so
        # ``nab lock`` without ``--groups`` clears the exactly-one minimum.
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'a = ["foo==1.0"]\n'
            "b = []\n"
        )

        _resolved(
            pyproject,
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(
                    _groups_conflict("a", "b", policy=ConflictPolicy.EXACTLY_ONE),
                ),
                default_groups=("a",),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = planned_resolves
        (fork,) = call.forks
        assert "foo==1.0" in [str(r) for r in fork.requirements]

    def test_default_groups_drive_forking_with_cli_groups(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        # ``default-groups = ["b22"]`` plus ``--groups b23`` activates two
        # members of an at-most-one set: each fork carries one member.
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'b22 = ["black==22.0"]\n'
            'b23 = ["black==23.0"]\n'
        )

        _resolved(
            pyproject,
            groups=["b23"],
            inputs=ResolveInputs(
                build_policy=BuildPolicy.NEVER,
                conflicts=(_groups_conflict("b22", "b23"),),
                default_groups=("b22",),
            ),
            targets=Matrix(
                python="==3.11", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        (call,) = planned_resolves
        forks = call.forks
        assert len(forks) == 2
        selections = {f.selection for f in forks}
        assert selections == {
            (("group", "b22"),),
            (("group", "b23"),),
        }


class TestResolvePyprojectVcs:
    """VCS direct-URL requirements get admission-checked before drop."""

    def test_default_requires_a_vcs_source_declaration(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\ndependencies = "
            f'["foo @ git+https://github.com/foo/bar.git@{_FORTY}"]\n',
        )

        with pytest.raises(UnsupportedVcsError, match=r'vcs\.policy is "declared"'):
            _resolved(pyproject, python_version="3.12.0")

    def test_admitted_vcs_dependency_raises_not_implemented(
        self, tmp_path: Path
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\ndependencies = "
            f'["foo @ git+https://github.com/foo/bar.git@{_FORTY}"]\n'
        )

        with pytest.raises(NotImplementedError, match="to vcs-sources"):
            _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(vcs=_GITHUB_HTTPS),
            )

    def test_refused_dependency_closes_the_transport(
        self, caplog: pytest.LogCaptureFixture, tmp_path: Path
    ) -> None:
        """Refusing the dependency closes its transport once without a fetch error."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            "[project]\ndependencies = "
            f'["foo @ git+https://github.com/foo/bar.git@{_FORTY}"]\n',
        )
        transport = _NoIndexTransport()

        with pytest.raises(UnsupportedVcsError):
            _resolved(pyproject, transport, python_version="3.12.0")

        fetch_errors = [
            record.getMessage()
            for record in caplog.records
            if record.name == "nab_project.fetch.coordinator"
            and record.levelno >= logging.ERROR
        ]

        assert fetch_errors == []
        assert transport.close_calls == 1


class TestResolvePyprojectLockShape:
    """A successful target carries a lock for the versions it resolved."""

    @pytest.mark.usefixtures("conflict_fetch_port")
    def test_returns_resolution_result(self, tmp_path: Path) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text('[project]\ndependencies = ["foo>=1.0"]\n')

        result = _resolved(project, python_version="3.12.0")
        (row,) = result.target_results

        assert isinstance(result, ResolveResult)
        assert row.lock is not None
        assert row.lock.target is row.target
        assert build_lock_input(result).targets[row.target.label] is row.lock
        _assert_locked_pins(result, {"foo": "3.0"})

    @pytest.mark.parametrize(
        ("inputs", "index"),
        [
            pytest.param(ResolveInputs(), "https://pypi.org/simple/", id="default"),
            pytest.param(
                ResolveInputs(
                    indexes=(IndexConfig("private", "https://custom.index/simple/"),)
                ),
                "https://custom.index/simple/",
                id="private",
            ),
        ],
    )
    def test_resolve_uses_the_selected_index(
        self,
        tmp_path: Path,
        respx_mock: respx.MockRouter,
        inputs: ResolveInputs,
        index: str,
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text('[project]\ndependencies = ["foo"]\n')
        listing, metadata = _serve_wheel(respx_mock, "foo", index=index)

        result = _resolved(project, HttpxAsyncTransport(), inputs=inputs)

        assert _pins(result) == {"foo": Version("1.0")}
        assert listing.call_count == metadata.call_count == 1


class TestSpecificModeTargetPlan:
    """Resolve and lock a local wheel for the requested environment."""

    @pytest.fixture
    def wheel_inputs(self, tmp_path: Path) -> ResolveInputs:
        index = tmp_path / "wheels"
        index.mkdir()
        make_installable_wheel(index / "foo-1-py3-none-any.whl", "foo", "1")
        make_installable_wheel(
            index / "foo-2-py3-none-any.whl", "foo", "2", requires_python=">=3.12.4"
        )
        make_installable_wheel(
            index / "winonly-1-py3-none-win_amd64.whl",
            "winonly",
            "1",
            tags=("py3-none-win_amd64",),
        )
        return ResolveInputs(
            build_policy=BuildPolicy.NEVER,
            indexes=(IndexConfig("wheels", index.as_uri()),),
        )

    @pytest.mark.parametrize("requires_python", [None, ">=3.9"])
    def test_resolves_for_the_host(
        self, tmp_path: Path, wheel_inputs: ResolveInputs, requires_python: str | None
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo>=1"]\n', encoding="utf-8")
        inputs = wheel_inputs.replace(requires_python=requires_python)

        result = _resolved(
            pyproject, HttpxAsyncTransport(), inputs=inputs, offline=True
        )

        (target_result,) = result.target_results
        assert target_result.target == ResolveTarget.for_host()
        assert target_result.target.host_faithful
        assert target_result.target.marker_env == default_environment()
        assert target_result.require_lock().pins.keys() == {"foo"}
        assert (
            build_lock_input(result, inputs=inputs).requires_python == requires_python
        )

    def test_python_retargets_the_host(
        self, tmp_path: Path, wheel_inputs: ResolveInputs
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n', encoding="utf-8")

        inputs = wheel_inputs.replace(requires_python=">=3.10")

        result = _resolved(
            pyproject,
            HttpxAsyncTransport(),
            inputs=inputs,
            offline=True,
            python_version="3.10.5",
        )

        (target_result,) = result.target_results
        assert target_result.target.python_full_version == "3.10.5"
        assert target_result.target.platform_id == "host"
        assert target_result.pins == {"foo": Version("1")}
        assert build_lock_input(result, inputs=inputs).requires_python == ">=3.10"

    def test_declared_platform_controls_markers_and_wheel_tags(
        self, tmp_path: Path, wheel_inputs: ResolveInputs
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\ndependencies = ["foo", "winonly; sys_platform == \'win32\'"]\n',
            encoding="utf-8",
        )

        result = _resolved(
            pyproject,
            HttpxAsyncTransport(),
            inputs=wheel_inputs,
            offline=True,
            targets=(
                ResolveTarget.for_declared(
                    python_version="3.11", spec=PlatformSpec("windows_amd64")
                ),
            ),
        )

        (target_result,) = result.target_results
        assert target_result.target.platform_id == "windows_amd64"
        assert target_result.target.marker_env["sys_platform"] == "win32"
        assert target_result.target.python_version == "3.11"
        assert not target_result.target.host_faithful
        assert target_result.pins == {"foo": Version("1"), "winonly": Version("1")}

    def test_declared_python_keeps_the_micro_version(
        self, tmp_path: Path, wheel_inputs: ResolveInputs
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n', encoding="utf-8")
        inputs = wheel_inputs.replace(requires_python=">=3.10")

        result = _resolved(
            pyproject,
            HttpxAsyncTransport(),
            inputs=inputs,
            offline=True,
            targets=(
                ResolveTarget.for_declared(
                    python_version="3.12",
                    spec=PlatformSpec("linux_aarch64"),
                    python_full_version="3.12.4",
                ),
            ),
        )

        (target_result,) = result.target_results
        assert target_result.target.python_full_version == "3.12.4"
        assert target_result.pins == {"foo": Version("2")}
        assert build_lock_input(result, inputs=inputs).requires_python == ">=3.10"


class TestLoadGroupRequirements:
    """``_load_group_requirements`` reads the ``[dependency-groups]``
    table.  Empty selection short-circuits; missing table raises so
    a typo in ``--group`` does not silently expand to nothing."""

    def test_empty_selection_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("[project]\nname = 'x'\n")
        assert _group_requirements(dependency_groups(load_path(path)), [], path) == []

    def test_missing_table_raises_with_selected_names(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("[project]\nname = 'x'\n")
        with pytest.raises(LookupError, match=r"\[dependency-groups\] is missing"):
            _group_requirements(dependency_groups(load_path(path)), ["dev"], path)

    def test_returns_requirements_for_selected_groups(self, tmp_path: Path) -> None:
        """Selected groups expand into ``Requirement`` instances."""
        path = tmp_path / "pyproject.toml"
        path.write_text(
            "[project]\nname = 'x'\n[dependency-groups]\ndev = ['pytest>=7']\n"
        )
        reqs = _group_requirements(dependency_groups(load_path(path)), ["dev"], path)
        assert [str(r) for r in reqs] == ["pytest>=7"]


class TestLoadExtraRequirements:
    """``_load_extra_requirements`` reads
    ``[project.optional-dependencies]``.  Empty selection short-circuits;
    missing table raises so a typo in ``--extra`` cannot silently
    expand to nothing.
    """

    def test_empty_selection_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("[project]\nname = 'x'\n")
        assert _extra_requirements(_tables(path), [], path) == []

    def test_missing_table_raises_with_selected_names(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("[project]\nname = 'x'\n")
        with pytest.raises(
            LookupError,
            match=r"\[project.optional-dependencies\] is",
        ):
            _extra_requirements(_tables(path), ["test"], path)

    def test_returns_requirements_for_selected_extras(self, tmp_path: Path) -> None:
        """Selected extras expand into ``Requirement`` instances, with
        self-references walked transitively to their underlying deps.
        The self-reference itself does not survive as a requirement: the
        project is the root, not an index candidate.
        """
        path = tmp_path / "pyproject.toml"
        path.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\n"
            "test = ['pytest>=7']\n"
            "all = ['x[test]']\n"
        )
        reqs = _extra_requirements(_tables(path), ["all"], path)
        names = sorted(r.name for r in reqs)
        assert "pytest" in names
        assert "x" not in names

    def test_selected_extra_name_canonicalized(self, tmp_path: Path) -> None:
        """A --extra form differing only by case or separator still resolves."""
        path = tmp_path / "pyproject.toml"
        path.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\n"
            "my-extra = ['requests']\n"
        )
        reqs = _extra_requirements(_tables(path), ["My_Extra"], path)
        assert [r.name for r in reqs] == ["requests"]

    def test_self_ref_marker_rides_onto_the_deps_it_reaches(
        self, tmp_path: Path
    ) -> None:
        """A self-ref marker applies to the deps its extra pulls in.

        The condition is carried rather than evaluated here, so the per-target
        parse is what drops the dep on an environment the marker excludes;
        ``build_resolver_inputs`` below is where that is asserted.
        """
        path = tmp_path / "pyproject.toml"
        path.write_text(
            "[project]\nname = 'x'\n"
            "[project.optional-dependencies]\n"
            "fast = ['some-dep']\n"
            "all = [\"x[fast]; python_version < '3.10'\"]\n"
        )
        (req,) = _extra_requirements(_tables(path), ["all"], path)
        assert req.name == "some-dep"
        assert str(req.marker) == 'python_version < "3.10"'

        excluded = build_resolver_inputs(
            [req],
            VcsConfig(),
            environment={"python_version": "3.12", "python_full_version": "3.12.0"},
            marker_holds=dependency_marker_holds,
        ).ranges
        assert "some-dep" not in excluded


class TestBuildResolverInputs:
    """``build_resolver_inputs`` folds duplicate names by intersection."""

    def test_duplicate_name_intersects(self) -> None:
        """Two requirements for one package combine to their overlap."""
        reqs = [Requirement("foo>=2.0"), Requirement("foo<3.0")]
        resolver_requirements = build_resolver_inputs(
            reqs,
            VcsConfig(),
            environment={},
            marker_holds=dependency_marker_holds,
        ).ranges
        foo = resolver_requirements["foo"]
        assert Version("2.5") in foo
        assert Version("1.0") not in foo
        assert Version("5.0") not in foo

    def test_conflicting_names_stay_separate_roots(self) -> None:
        """Contradictory requirements reach the solver as their own clauses."""
        reqs = [Requirement("foo==1.0"), Requirement("foo==2.0")]
        inputs = build_resolver_inputs(
            reqs,
            VcsConfig(),
            environment={},
            marker_holds=dependency_marker_holds,
        )
        assert [(root.package, root.origin) for root in inputs.roots] == [
            ("foo", "foo==1.0"),
            ("foo", "foo==2.0"),
        ]
        assert inputs.ranges["foo"].is_empty

    def test_a_repeated_extra_gets_one_proxy_root(self) -> None:
        """A second mention of the same extra adds no second proxy clause."""
        reqs = [Requirement("foo[dev]>1"), Requirement("foo[dev]<9")]
        inputs = build_resolver_inputs(
            reqs,
            VcsConfig(),
            environment={},
            marker_holds=dependency_marker_holds,
        )
        assert [root.package for root in inputs.roots] == ["foo", "foo[dev]", "foo"]

    @pytest.mark.parametrize(
        "marker", ['extra == "test"', '"test" == extra', '"test" == "extra"']
    )
    def test_root_extra_marker_warns(
        self, marker: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Warn about a dropped root requirement with the extra on either side."""
        reqs = [Requirement(f"foo; {marker}")]
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            resolver_requirements = build_resolver_inputs(
                reqs,
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            ).ranges
        assert "foo" not in resolver_requirements
        assert any("membership marker" in rec.message for rec in caplog.records)

    def test_root_extras_set_marker_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A root ``"x" in extras`` marker is dropped with a warning, not a crash."""
        reqs = [Requirement('foo ; "x" in extras')]
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            resolver_requirements = build_resolver_inputs(
                reqs,
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            ).ranges
        assert "foo" not in resolver_requirements
        assert any("membership marker" in rec.message for rec in caplog.records)

    def test_root_dependency_groups_marker_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A root ``in dependency_groups`` marker is dropped with a warning."""
        reqs = [Requirement('foo ; "dev" in dependency_groups')]
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            resolver_requirements = build_resolver_inputs(
                reqs,
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            ).ranges
        assert "foo" not in resolver_requirements
        assert any("membership marker" in rec.message for rec in caplog.records)

    def test_extra_marker_without_spaces_warns(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """packaging normalises the marker before the scan."""
        reqs = [Requirement('foo ; extra=="test"')]
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            build_resolver_inputs(
                reqs,
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            )
        assert any("membership marker" in rec.message for rec in caplog.records)

    def test_extras_of_package_syntax_does_not_warn(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``pkg[redis]`` is the syntax the warning points at; it must not warn."""
        reqs = [Requirement("foo[redis]")]
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            resolver_requirements = build_resolver_inputs(
                reqs,
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            ).ranges
        assert "foo" in resolver_requirements
        assert not caplog.records

    @pytest.mark.parametrize(
        "marker",
        [
            'python_version < "3.0"',
            'sys_platform == "extras"',
            'sys_platform == "dependency_groups"',
            'sys_platform == "extra == debug"',
            '"extras" == sys_platform',
        ],
    )
    def test_env_gated_drop_is_silent(
        self, marker: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A requirement dropped by a plain env marker stays silent."""
        reqs = [Requirement(f"foo; {marker}")]
        env = {
            "python_version": "3.11",
            "python_full_version": "3.11.2",
            "sys_platform": "linux",
        }
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            resolver_requirements = build_resolver_inputs(
                reqs,
                VcsConfig(),
                environment=env,
                marker_holds=dependency_marker_holds,
            ).ranges
        assert "foo" not in resolver_requirements
        assert not caplog.records

    def test_root_requirement_warning_points_at_extras_of_package(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The requirement pass names a root requirement and points at pkg[extra]."""
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            build_resolver_inputs(
                [Requirement('foo<2.0 ; extra == "fast"')],
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            )

        (record,) = caplog.records

        assert record.message.startswith(
            "Root requirement 'foo<2.0; extra == \"fast\"'"
        )
        assert "try: use pkg[extra] to select an extra" in record.message

    def test_selected_project_extra_does_not_bind_markers_on_base_requirements(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        selected = expand_extra_requirements(
            {"fast": ["bar"]}, "proj", ["fast"], bind_extra_markers=True
        )
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            result = build_resolver_inputs(
                [Requirement('foo<2.0; extra == "fast"'), *selected],
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
            )

        assert set(result.ranges) == {"bar"}
        (record,) = caplog.records
        assert (
            "Selecting an extra or group adds its requirements directly"
            in record.message
        )
        assert "no extra or dependency group is active" not in record.message

    def test_unknown_kind_is_named_after_itself(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``kind`` is a free string, so one with no subject warns, not raises."""
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            build_resolver_inputs(
                [Requirement('foo<2.0 ; extra == "fast"')],
                VcsConfig(),
                environment={},
                marker_holds=dependency_marker_holds,
                kind="override",
            )

        (record,) = caplog.records
        assert record.message.startswith("Override 'foo<2.0; extra == \"fast\"'")

    def test_repeated_text_warns_once_per_kind(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One warned set covers both passes, and each keeps its own wording.

        A target's requirement pass and constraint pass share the set, so a
        project that writes the same line in both must still get the advice
        that fits a constraint.
        """
        reqs = [Requirement('foo<2.0 ; extra == "fast"')]
        warned: set[tuple[str, str]] = set()
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            for kind in ("requirement", "requirement", "constraint"):
                build_resolver_inputs(
                    reqs,
                    VcsConfig(),
                    environment={},
                    marker_holds=dependency_marker_holds,
                    kind=kind,
                    warned=warned,
                )

        subjects = [rec.message.split(" '", 1)[0] for rec in caplog.records]
        assert subjects == ["Root requirement", "Constraint"]

    def test_multi_extra_proxy_keys_sorted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Extra proxy keys are inserted in sorted order.

        ``Requirement.extras`` is a set with PYTHONHASHSEED-dependent order, and
        the insertion order of the proxy keys becomes the resolver's
        ``root_package_order`` tiebreak. A reversed extras order must still give
        the sorted keys.
        """
        req = Requirement("demo[x,y,z]")
        monkeypatch.setattr(req, "extras", ["z", "y", "x"])
        resolver_requirements = build_resolver_inputs(
            [req],
            VcsConfig(),
            environment={},
            marker_holds=dependency_marker_holds,
        ).ranges
        proxy_keys = [k for k in resolver_requirements if k.startswith("demo[")]
        assert proxy_keys == ["demo[x]", "demo[y]", "demo[z]"]


class TestBuildConstraints:
    """``_build_constraints`` folds duplicate constraint lines."""

    def test_duplicate_constraint_intersects(self) -> None:
        """Two constraint lines for one package combine to their overlap."""
        out = _build_constraints(
            ResolveInputs(constraints=("foo>=2.0", "foo<3.0")), environment={}
        )
        assert Version("2.5") in out["foo"]
        assert Version("1.0") not in out["foo"]
        assert Version("5.0") not in out["foo"]

    def test_conflicting_constraints_raise(self) -> None:
        """Pinned-but-different constraint lines for one package raise."""
        with pytest.raises(ResolutionError, match="conflicting constraints"):
            _build_constraints(
                ResolveInputs(constraints=("foo==1.0", "foo==2.0")), environment={}
            )

    def test_marker_false_constraint_dropped(self) -> None:
        """A constraint whose marker is False is not applied."""
        env = {"python_version": "3.12"}
        out = _build_constraints(
            ResolveInputs(constraints=('foo<2.0 ; python_version < "3.0"',)),
            environment=env,
        )
        assert "foo" not in out

    def test_marker_true_constraint_applied(self) -> None:
        """A constraint whose marker is True still restricts the range."""
        env = {"python_version": "3.12"}
        out = _build_constraints(
            ResolveInputs(constraints=('foo<2.0 ; python_version >= "3.0"',)),
            environment=env,
        )
        assert Version("1.0") in out["foo"]
        assert Version("5.0") not in out["foo"]

    def test_constraint_with_extras_rejected(self) -> None:
        """A constraint carrying extras is rejected, matching pip."""
        with pytest.raises(ConfigError, match="extras"):
            _build_constraints(
                ResolveInputs(constraints=("foo[dev]<2.0",)), environment={}
            )

    def test_constraint_with_extras_rejected_under_false_marker(self) -> None:
        """Extras on a constraint are rejected even when its marker is False.

        pip rejects constraint extras at parse, before evaluating the marker,
        and the universal path does the same. The extras guard must run before
        the marker drop so a marker-false constraint is not silently accepted.
        """
        with pytest.raises(ConfigError, match="extras"):
            _build_constraints(
                ResolveInputs(constraints=('foo[dev]<2.0 ; python_version < "3.0"',)),
                environment={"python_version": "3.12"},
            )

    def test_set_marker_constraint_dropped(self) -> None:
        """A constraint gated on a lockfile-only set marker drops, not crashes."""
        out = _build_constraints(
            ResolveInputs(constraints=('foo<2.0 ; "x" in extras',)), environment={}
        )
        assert "foo" not in out

    def _drop_warning(
        self,
        caplog: pytest.LogCaptureFixture,
        constraint: str = 'foo<2.0 ; extra == "fast"',
        environment: dict[str, str] | None = None,
    ) -> str:
        """The one warning a membership-gated constraint logs when dropped."""
        with caplog.at_level("WARNING", logger="nab_provider.requirements.inputs"):
            out = _build_constraints(
                ResolveInputs(constraints=(constraint,)),
                environment={} if environment is None else environment,
            )

        assert "foo" not in out
        (record,) = caplog.records
        return record.message

    def test_dropped_constraint_warning_names_a_constraint(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The drop warning names the entry a constraint, not a root requirement."""
        message = self._drop_warning(caplog)

        assert message.startswith("Constraint 'foo<2.0; extra == \"fast\"'")
        assert "Root requirement" not in message

    def test_dropped_constraint_warning_omits_pkg_extra(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The constraint parser refuses the pkg[extra] form."""
        message = self._drop_warning(caplog)

        assert "pkg[extra]" not in message
        assert (
            "try: drop the membership test from the marker and keep the rest" in message
        )

    def test_dropped_group_constraint_warning_omits_the_extras_rule(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A group membership has no extras syntax, so that sentence stays out."""
        message = self._drop_warning(caplog, 'foo<2.0 ; "docs" in dependency_groups')

        assert "cannot carry extras" not in message
        assert (
            "try: drop the membership test from the marker and keep the rest" in message
        )

    def test_dropped_constraint_repair_still_bounds_the_package(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The repair the warning asks for parses and still bounds foo."""
        message = self._drop_warning(caplog)

        assert message.endswith(
            "try: drop the membership test from the marker and keep the rest"
        )

        inputs = ResolveInputs(constraints=("foo<2.0",))
        out = _build_constraints(inputs, environment={})

        assert Version("1.0") in out["foo"]
        assert Version("5.0") not in out["foo"]

    def test_repaired_compound_marker_keeps_its_environment_test(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Keeping the rest of the marker leaves foo unbound on other interpreters.

        Dropping the whole marker instead would bound foo everywhere, which
        is not what the project wrote.
        """
        on_39 = {"python_version": "3.9", "python_full_version": "3.9.18"}
        message = self._drop_warning(
            caplog,
            'foo<2.0 ; extra == "fast" and python_version < "3.10"',
            environment=on_39,
        )

        assert message.endswith(
            "try: drop the membership test from the marker and keep the rest"
        )

        inputs = ResolveInputs(constraints=("foo<2.0 ; python_version < '3.10'",))
        out = _build_constraints(inputs, environment=on_39)

        assert Version("1.0") in out["foo"]
        assert Version("5.0") not in out["foo"]

        on_311 = {"python_version": "3.11", "python_full_version": "3.11.2"}

        assert "foo" not in _build_constraints(inputs, environment=on_311)


class TestResolvePyprojectConflicts:
    """End-to-end: contradictory folded requirements fail loudly."""

    def test_conflicting_groups_raise_resolution_error(self, tmp_path: Path) -> None:
        """Two groups pinning one package to different versions raise.

        The ``nab lock --all-groups`` shape: every group folds into the
        root, so two groups that pin one package differently must fail.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["foo"]\n'
            "[dependency-groups]\n"
            'g1 = ["bar==1.0"]\n'
            'g2 = ["bar==2.0"]\n'
        )

        with pytest.raises(ResolutionError, match="bar=="):
            _resolved(
                pyproject,
                python_version="3.12.0",
                groups=["g1", "g2"],
            )


class TestLoadGroupRequirementsByGroup:
    """``_load_group_requirements_by_group`` keeps group origin.

    Same expansion path as ``_load_group_requirements`` but returns a
    mapping of group name to its own list of requirements so a later
    check can name the group a requirement came from.
    """

    def test_empty_selection_returns_empty(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("[project]\nname = 'x'\n")
        assert (
            _group_requirements_by_group(dependency_groups(load_path(path)), [], path)
            == {}
        )

    def test_missing_table_raises_with_selected_names(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text("[project]\nname = 'x'\n")
        with pytest.raises(LookupError, match=r"\[dependency-groups\] is missing"):
            _group_requirements_by_group(
                dependency_groups(load_path(path)), ["dev"], path
            )

    def test_maps_each_group_to_its_requirements(self, tmp_path: Path) -> None:
        path = tmp_path / "pyproject.toml"
        path.write_text(
            "[project]\nname = 'x'\n"
            "[dependency-groups]\n"
            "dev = ['pytest>=7']\n"
            "docs = ['sphinx<7', 'furo']\n"
        )
        per_group = _group_requirements_by_group(
            dependency_groups(load_path(path)), ["dev", "docs"], path
        )
        assert [str(r) for r in per_group["dev"]] == ["pytest>=7"]
        assert [str(r) for r in per_group["docs"]] == ["sphinx<7", "furo"]


class TestCheckGroupDisjointness:
    """``check_group_disjointness`` names the two conflicting groups."""

    def test_direct_conflict_names_both_groups(self) -> None:
        per_group = {
            "docs": [Requirement("sphinx<7")],
            "test": [Requirement("sphinx>=7")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        message = str(info.value)
        assert "'docs'" in message
        assert "'test'" in message
        assert "sphinx" in message
        assert "sphinx<7" in message
        assert "sphinx>=7" in message

    def test_message_sorts_group_names(self) -> None:
        """Group order in the message is sorted, not insertion order."""
        per_group = {
            "test": [Requirement("sphinx>=7")],
            "docs": [Requirement("sphinx<7")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        message = str(info.value)
        assert message.index("'docs'") < message.index("'test'")

    def test_no_conflict_is_silent(self) -> None:
        per_group = {
            "docs": [Requirement("sphinx>=6,<8")],
            "test": [Requirement("sphinx>=7")],
        }
        check_group_disjointness(per_group, [_target({})])

    def test_disjoint_packages_do_not_conflict(self) -> None:
        """Groups touching different packages never conflict."""
        per_group = {
            "docs": [Requirement("sphinx<7")],
            "test": [Requirement("pytest>=8")],
        }
        check_group_disjointness(per_group, [_target({})])

    def test_single_group_pairs_with_nobody(self) -> None:
        per_group = {"docs": [Requirement("sphinx<7")]}
        check_group_disjointness(per_group, [_target({})])

    def test_single_group_that_cannot_hold_is_named(self) -> None:
        """One group contradicting itself is reported without a partner."""
        per_group = {"docs": [Requirement("sphinx<7"), Requirement("sphinx>=7")]}
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        assert str(info.value) == (
            "Dependency group 'docs' has conflicting requirements on 'sphinx':"
            " sphinx<7, sphinx>=7."
        )

    def test_empty_mapping_is_noop(self) -> None:
        check_group_disjointness({}, [_target({})])

    def test_marker_filtered_requirement_is_skipped(self) -> None:
        """A requirement whose marker is False under the env is ignored."""
        per_group = {
            "docs": [Requirement("sphinx<7")],
            "test": [Requirement("sphinx>=7 ; python_version < '3'")],
        }
        check_group_disjointness(per_group, [_target({"python_version": "3.12"})])

    def test_within_group_intersection_before_pairwise(self) -> None:
        """A group's own two ranges fold before the cross-group check.

        ``docs`` folds to ``>=6,<7``; ``test`` pins ``>=7``; the pair is
        empty so the conflict is reported.
        """
        per_group = {
            "docs": [Requirement("sphinx>=6"), Requirement("sphinx<7")],
            "test": [Requirement("sphinx>=7")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        assert "sphinx" in str(info.value)

    def test_three_groups_names_the_conflicting_pair(self) -> None:
        """With three groups, only the conflicting pair is named."""
        per_group = {
            "docs": [Requirement("sphinx<7")],
            "lint": [Requirement("ruff>=0.5")],
            "test": [Requirement("sphinx>=7")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        message = str(info.value)
        assert "'docs'" in message
        assert "'test'" in message
        assert "'lint'" not in message

    def test_url_requirement_does_not_conflict(self) -> None:
        """A URL requirement has no version range, so it never conflicts."""
        per_group = {
            "docs": [Requirement("sphinx @ https://example.com/sphinx.whl")],
            "test": [Requirement("sphinx>=7")],
        }
        check_group_disjointness(per_group, [_target({})])

    def test_extras_only_requirement_does_not_conflict(self) -> None:
        """An extras-only requirement carries a full range, so no conflict."""
        per_group = {
            "docs": [Requirement("sphinx[docs]")],
            "test": [Requirement("sphinx>=7")],
        }
        check_group_disjointness(per_group, [_target({})])

    def test_self_empty_group_does_not_blame_an_unversioned_group(self) -> None:
        """Name only the group whose requirements conflict."""
        per_group = {
            "alpha": [Requirement("sphinx>=7"), Requirement("sphinx<6")],
            "beta": [Requirement("sphinx")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        assert str(info.value) == (
            "Dependency group 'alpha' has conflicting requirements on 'sphinx':"
            " sphinx>=7, sphinx<6."
        )

    def test_self_empty_group_does_not_blame_an_overlapping_group(self) -> None:
        """The other groups naming the package are not reported."""
        per_group = {
            "alpha": [Requirement("sphinx>=7"), Requirement("sphinx<6")],
            "beta": [Requirement("sphinx")],
            "gamma": [Requirement("sphinx>=2")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        message = str(info.value)
        assert "'alpha'" in message
        assert "'beta'" not in message
        assert "'gamma'" not in message

    def test_self_empty_group_on_one_package_still_pairs_on_another(self) -> None:
        """The self-empty skip is per package, not per group."""
        per_group = {
            "a": [Requirement("x>=2"), Requirement("x<1"), Requirement("y<3")],
            "b": [Requirement("y>=4")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        assert str(info.value) == (
            "Dependency group 'a' has conflicting requirements on 'x':"
            " x>=2, x<1.;"
            " Dependency groups 'a' and 'b' conflict on 'y':"
            " group 'a' requires y<3 but group 'b' requires y>=4."
        )

    def test_umbrella_group_is_not_blamed_for_the_pair_it_includes(self) -> None:
        """An umbrella group is named alone, not paired with its members.

        ``dev`` here is ``lint`` plus ``test`` expanded.
        """
        per_group = {
            "dev": [Requirement("sphinx<6"), Requirement("sphinx>=7")],
            "lint": [Requirement("sphinx>=7")],
            "test": [Requirement("sphinx<6")],
        }
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        assert str(info.value) == (
            "Dependency group 'dev' has conflicting requirements on 'sphinx':"
            " sphinx<6, sphinx>=7.;"
            " Dependency groups 'lint' and 'test' conflict on 'sphinx':"
            " group 'lint' requires sphinx>=7 but group 'test' requires sphinx<6."
        )

    def test_umbrella_group_through_include_group_is_named_alone(
        self, tmp_path: Path
    ) -> None:
        """The same shape read through a real ``include-group`` table."""
        path = tmp_path / "pyproject.toml"
        path.write_text(
            "[project]\nname = 'x'\n"
            "[dependency-groups]\n"
            "dev = [{ include-group = 'lint' }, { include-group = 'test' }]\n"
            "lint = ['sphinx>=7']\n"
            "test = ['sphinx<6']\n"
        )
        per_group = _group_requirements_by_group(
            dependency_groups(load_path(path)), ["dev", "lint", "test"], path
        )
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, [_target({})])
        assert str(info.value) == (
            "Dependency group 'dev' has conflicting requirements on 'sphinx':"
            " sphinx>=7, sphinx<6.;"
            " Dependency groups 'lint' and 'test' conflict on 'sphinx':"
            " group 'lint' requires sphinx>=7 but group 'test' requires sphinx<6."
        )


class TestFindGroupConflictsManyGroups:
    """``_find_group_conflicts`` only compares groups sharing a package.

    With many groups that touch distinct packages, the package-inverted
    walk must compare just the groups that name the same package, so the
    one true conflict is found and the unrelated groups produce nothing.
    """

    _GROUP_COUNT = 50
    _LEFT = "g10"
    _RIGHT = "g37"

    def _disjoint_groups(self) -> dict[str, list[Requirement]]:
        """Build groups that each require only their own unique package."""
        return {
            f"g{i:02d}": [Requirement(f"pkg{i:02d}>=1")]
            for i in range(self._GROUP_COUNT)
        }

    def test_single_conflicting_pair_is_found(self) -> None:
        """One incompatible shared package yields exactly one conflict."""
        per_group = self._disjoint_groups()
        per_group[self._LEFT].append(Requirement("shared<2"))
        per_group[self._RIGHT].append(Requirement("shared>=2"))
        empty_groups, conflicts = _find_group_conflicts(per_group, environment={})
        assert empty_groups == []
        assert len(conflicts) == 1
        conflict = conflicts[0]
        assert conflict.left_group == self._LEFT
        assert conflict.right_group == self._RIGHT
        assert conflict.left_group < conflict.right_group
        assert conflict.package == "shared"
        assert conflict.left_req == "shared<2"
        assert conflict.right_req == "shared>=2"

    def test_disjoint_variant_finds_nothing(self) -> None:
        """The same shared package with overlapping ranges is no conflict."""
        per_group = self._disjoint_groups()
        per_group[self._LEFT].append(Requirement("shared>=1"))
        per_group[self._RIGHT].append(Requirement("shared<5"))
        assert _find_group_conflicts(per_group, environment={}) == ([], [])

    def test_self_empty_group_pairs_with_nobody(self) -> None:
        """One group's own contradiction stays out of the pairwise walk."""
        per_group = self._disjoint_groups()
        per_group[self._LEFT].extend(
            [Requirement("shared>=2"), Requirement("shared<1")]
        )
        per_group[self._RIGHT].append(Requirement("shared>=1"))
        empty_groups, conflicts = _find_group_conflicts(per_group, environment={})
        assert [(item.group, item.package) for item in empty_groups] == [
            (self._LEFT, "shared")
        ]
        assert conflicts == []


class TestResolvePyprojectGroupConflict:
    def test_conflict_message_names_groups(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["foo"]\n'
            "[dependency-groups]\n"
            'docs = ["sphinx<7"]\n'
            'test = ["sphinx>=7"]\n'
        )

        with pytest.raises(ResolutionError) as info:
            _resolved(
                pyproject,
                python_version="3.12.0",
                groups=["docs", "test"],
            )

        message = str(info.value)
        assert "Dependency groups" in message
        assert "'docs'" in message
        assert "'test'" in message
        assert "sphinx" in message

    def test_self_empty_group_names_only_itself(self, tmp_path: Path) -> None:
        """A group that cannot hold alone is named without its neighbour."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = []\n'
            "[dependency-groups]\n"
            'alpha = ["sphinx>=7", "sphinx<6"]\n'
            'beta = ["sphinx"]\n'
        )

        with pytest.raises(ResolutionError) as info:
            resolve_for_targets(
                pyproject,
                _NoIndexTransport(),
                targets=(ResolveTarget.for_host_python("3.12.0"),),
                groups=["alpha", "beta"],
            )

        assert str(info.value) == (
            "Dependency group 'alpha' has conflicting requirements on 'sphinx':"
            " sphinx>=7, sphinx<6."
        )

    @pytest.mark.usefixtures("group_conflict_fetch_port")
    def test_single_group_resolves(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["foo>=1.0"]\n'
            "[dependency-groups]\n"
            'docs = ["sphinx<7"]\n'
        )

        result = _resolved(
            pyproject,
            python_version="3.12.0",
            groups=["docs"],
        )

        _assert_locked_pins(result, {"foo": "2.0", "sphinx": "6.0"})

    @pytest.mark.usefixtures("group_conflict_fetch_port")
    def test_no_groups_resolves(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo>=1.0"]\n')

        result = _resolved(pyproject, python_version="3.12.0")

        _assert_locked_pins(result, {"foo": "2.0"})

    @pytest.mark.usefixtures("group_conflict_fetch_port")
    def test_compatible_groups_resolve(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["foo>=1.0"]\n'
            "[dependency-groups]\n"
            'docs = ["sphinx>=6"]\n'
            'test = ["pytest>=8"]\n'
        )

        result = _resolved(
            pyproject,
            python_version="3.12.0",
            groups=["docs", "test"],
        )

        _assert_locked_pins(result, {"foo": "2.0", "sphinx": "7.0", "pytest": "8.0"})


def _diagnostics(error: ResolutionError) -> str:
    """Extract the verbose diagnostics attached to the solver failure."""
    text = error_message(error).render(verbose=True)
    return text.split("Diagnostics:")[1]


class TestAugmentResolutionError:
    """A failed target retains the provider evidence for its dependency proof."""

    @staticmethod
    def _no_versions_clause(
        package: str, allowed: VersionRange | None = None
    ) -> Incompatibility[str, Version]:
        constraint = VersionRange.full() if allowed is None else allowed
        return Incompatibility(
            [Term(package, constraint, positive=True)],
            cause=IncompatibilityCause.NO_VERSIONS,
        )

    def _provider_with_version_mismatch(self, package: str) -> Provider:
        """Record a >=2 mismatch against a listing containing only version 1.0."""
        provider = Provider(
            make_coordinator(listings={package: _index_wheels(package, "1.0")}),
            target=ResolveTarget.for_host_python("3.12.0"),
        )
        allowed = Requirement(f"{package}>=2").specifier.to_range()
        assert provider.choose_version(package, allowed) is None
        return provider

    def test_appends_diagnostics_for_no_versions_packages(self) -> None:
        clause = self._no_versions_clause("missing-pkg")
        exc = ResolutionError("base message", incompatibility=clause)
        provider = Provider(
            make_coordinator(listings={"missing-pkg": []}),
            target=ResolveTarget.for_host_python("3.12.0"),
        )
        assert provider.choose_version("missing-pkg", VersionRange.full()) is None

        _augment_resolution_error(exc, provider)

        text = str(exc)
        assert "Diagnostics:" in text
        assert "missing-pkg: package not found on any configured index" in text

    def test_no_op_when_incompatibility_is_none(self) -> None:
        exc = ResolutionError("base", incompatibility=None)
        provider = Provider(make_coordinator())

        _augment_resolution_error(exc, provider)

        assert str(exc) == "base"

    def test_no_op_when_no_reasons_recorded(self) -> None:
        clause = self._no_versions_clause("missing-pkg")
        exc = ResolutionError("base", incompatibility=clause)
        provider = Provider(make_coordinator())

        _augment_resolution_error(exc, provider)

        assert str(exc) == "base"

    def test_dedupes_packages_seen_multiple_times(self) -> None:
        allowed = Requirement("foo>=2").specifier.to_range()
        first = self._no_versions_clause("foo", allowed)
        second = self._no_versions_clause("foo", allowed)
        derived = Incompatibility[str, Version](
            [Term("foo", allowed, positive=True)],
            cause=IncompatibilityCause.DERIVED,
            cause_left=first,
            cause_right=second,
        )
        exc = ResolutionError("base", incompatibility=derived)
        provider = self._provider_with_version_mismatch("foo")

        _augment_resolution_error(exc, provider)

        text = str(exc)
        assert text.count("foo: no version matches the requirement") == 1

    @pytest.mark.parametrize(
        "grouped", [True, False], ids=["lookahead", "self-dependency"]
    )
    def test_failed_dependency_names_only_the_candidate(self, *, grouped: bool) -> None:
        candidate = Term("cand", VersionRange.full(), positive=True)
        blocked = VersionRange.singleton(Version("1"))
        terms = [candidate]
        if grouped:
            terms.append(Term("blocker", blocked, positive=True))
        clause = Incompatibility(
            terms,
            cause=IncompatibilityCause.DEPENDENCY,
            dependency_range=None if grouped else blocked,
        )

        assert list(_failed_terms(clause)) == [
            ("cand", VersionRange.full(), IncompatibilityCause.DEPENDENCY)
        ]

    @pytest.mark.parametrize(
        "cause", [IncompatibilityCause.NO_VERSIONS, IncompatibilityCause.DEPENDENCY]
    )
    def test_walk_skips_non_string_packages(self, cause: IncompatibilityCause) -> None:
        """The virtual root never becomes a package diagnosis."""
        terms = [Term(object(), VersionRange.full(), positive=True)]
        if cause is IncompatibilityCause.DEPENDENCY:
            terms.append(
                Term("blocker", VersionRange.singleton(Version("1")), positive=True)
            )
        clause = Incompatibility(terms, cause=cause)

        assert list(_failed_terms(clause)) == []

    def test_reported_gap_keeps_the_filtered_release_diagnosis(self) -> None:
        provider = Provider(
            make_coordinator(
                listings={
                    "leaf": [
                        make_wheel("2", package="leaf", requires_python=">=3.13"),
                        make_wheel("3", package="leaf"),
                    ]
                }
            ),
            target=ResolveTarget.for_host_python("3.12.0"),
        )
        missing = VersionRange.from_bounds(Version("4"), None)
        assert provider.choose_version("leaf", missing) is None
        proof = self._no_versions_clause("leaf", missing)
        gap = VersionRange.from_bounds(Version("2"), Version("3"), include_upper=False)
        error = ResolutionError("base", proof, unavailable_ranges={"leaf": gap})

        _augment_resolution_error(error, provider)

        assert "2 requires >=3.13" in error_message(error).render(verbose=True)

    def test_grouped_clause_hint_respects_failed_range(self) -> None:
        """A recorded mismatch applies only when the failure range excludes 1.0."""
        allowed = Requirement("cand>=3").specifier.to_range()
        clause = Incompatibility(
            [
                Term("cand", allowed, positive=True),
                Term("blocker", VersionRange.singleton(Version("1")), positive=True),
            ],
            cause=IncompatibilityCause.DEPENDENCY,
        )
        exc = ResolutionError("base message", incompatibility=clause)
        provider = self._provider_with_version_mismatch("cand")

        _augment_resolution_error(exc, provider)

        assert "cand: no version matches the requirement" in str(exc)

        admitted = self._no_versions_clause("cand", VersionRange.full())
        admitted_error = ResolutionError("base message", incompatibility=admitted)

        _augment_resolution_error(admitted_error, provider)

        assert str(admitted_error) == "base message"

    def test_walk_skips_real_dependency_clauses(self) -> None:
        clause = Incompatibility(
            [
                Term("parent", VersionRange.singleton(Version("1")), positive=True),
                Term("dep", VersionRange.full(), positive=False),
            ],
            cause=IncompatibilityCause.DEPENDENCY,
        )

        assert list(_failed_terms(clause)) == []

    def test_walk_visits_each_node_once(self) -> None:
        """A shared leaf in a diamond appears once, in proof order."""
        leaf = self._no_versions_clause("shared")
        first = self._no_versions_clause("first")
        last = self._no_versions_clause("last")
        derived = IncompatibilityCause.DERIVED
        left = Incompatibility([], cause=derived, cause_left=first, cause_right=leaf)
        right = Incompatibility([], cause=derived, cause_left=leaf, cause_right=last)
        proof = Incompatibility[str, Version](
            [Term("parent", VersionRange.full(), positive=True)],
            cause=derived,
            cause_left=left,
            cause_right=right,
        )

        assert list(_failed_terms(proof)) == [
            (name, VersionRange.full(), IncompatibilityCause.NO_VERSIONS)
            for name in ("first", "shared", "last")
        ]

    def test_walks_a_chain_deeper_than_the_recursion_limit(self) -> None:
        node = self._no_versions_clause("buried-pkg")
        for _ in range(sys.getrecursionlimit() + 100):
            node = Incompatibility(
                [],
                cause=IncompatibilityCause.DERIVED,
                cause_left=node,
            )

        assert list(_failed_terms(node)) == [
            ("buried-pkg", VersionRange.full(), IncompatibilityCause.NO_VERSIONS)
        ]

    def test_failed_target_retains_the_missing_package_diagnostic(
        self, tmp_path: Path
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\ndependencies = ["foo"]\n')
        coordinator = make_coordinator(listings={"foo": []})

        error = _resolve_failure(pyproject, coordinator)

        assert "Diagnostics:" in str(error)
        assert "foo: package not found on any configured index" in str(error)

    def test_transitive_conflict_reports_the_blocker(self, tmp_path: Path) -> None:
        """A transitive conflict names the blocker instead of a bare no-match.

        ``foo`` needs ``bar>=2`` and ``baz`` needs ``bar==1.0``, so
        look-ahead rejects every ``foo`` candidate.  The project wrote no
        specifier on ``foo``, so "no version matches the requirement"
        would point the user at a fix that does not exist.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo", "baz"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "3.0", "3.1"),
                "bar": _index_wheels("bar", "1.0", "2.0"),
                "baz": _index_wheels("baz", "5.0"),
            },
            metadata_by_version={
                "3.0": make_metadata("foo", "3.0", "bar>=2"),
                "3.1": make_metadata("foo", "3.1", "bar>=2"),
                "1.0": make_metadata("bar", "1.0"),
                "2.0": make_metadata("bar", "2.0"),
                "5.0": make_metadata("baz", "5.0", "bar==1.0"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert "foo: every version in range needs bar in >=2" in diagnostics
        assert "bar" in diagnostics
        assert "foo: no version matches the requirement" not in diagnostics

    def test_blocker_line_is_scoped_to_the_range_the_scan_covered(
        self, tmp_path: Path
    ) -> None:
        """The blocker line says "in range" when the ask excluded working versions.

        ``app`` bounds ``lib`` to ``>=3``, so the look-ahead sees only
        ``lib`` 3.0 and its ``dep==2.2``.  ``lib`` 2.0 and 1.2 declare no
        ``dep``, so an unqualified "every version" would be false of the
        package.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["app", "web"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "app": _index_wheels("app", "1.0"),
                "web": _index_wheels("web", "1.1"),
                "lib": _index_wheels("lib", "3.0", "2.0", "1.2"),
                "dep": _index_wheels("dep", "2.2", "2.1"),
            },
            metadata_by_version={
                "1.0": make_metadata("app", "1.0", "lib>=3"),
                "1.1": make_metadata("web", "1.1", "dep==2.1"),
                "3.0": make_metadata("lib", "3.0", "dep==2.2"),
                "2.0": make_metadata("lib", "2.0"),
                "1.2": make_metadata("lib", "1.2"),
                "2.2": make_metadata("dep", "2.2"),
                "2.1": make_metadata("dep", "2.1"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert (
            "lib: every version in range needs dep in ==2.2, but the resolve"
            " chose dep 2.1" in diagnostics
        )

    def test_filtered_release_is_not_reported_as_a_missing_version(
        self, tmp_path: Path
    ) -> None:
        """A filtered release reads as filtered rather than as absent.

        ``foo`` 2.0 matches ``foo>=2`` and only its ``Requires-Python``
        keeps it off a 3.12 target.  Its 1.0 survives, so the package has a
        version and the whole-listing wording does not fire.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo>=2"]\n',
            encoding="utf-8",
        )

        newer = make_wheel("2.0", package="foo", requires_python=">=3.13")
        coordinator = make_coordinator(
            listings={"foo": [newer, *_index_wheels("foo", "1.0")]},
            metadata_by_version={
                "2.0": make_metadata("foo", "2.0"),
                "1.0": make_metadata("foo", "1.0"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert "foo: no version in range supports Python 3.12" in diagnostics
        assert "no version matches the requirement" not in diagnostics

    @staticmethod
    def _self_dependency_result(
        *,
        requires_python: str | None = ">=3.13",
        minimum: str = "2",
        self_requirement: str = ">=4",
    ) -> ResolveResult:
        """Resolve a Python-filtered release beside an impossible self-dependency."""
        coordinator = make_coordinator(
            listings={
                "app": [make_wheel("1", package="app")],
                "bridge": [make_wheel("1", package="bridge")],
                "leaf": [
                    make_wheel("3", package="leaf"),
                    make_wheel("2", package="leaf", requires_python=requires_python),
                    make_wheel("1", package="leaf"),
                ],
            },
            metadata_by_url={
                "https://example.com/app-1-py3-none-any.whl.metadata": make_metadata(
                    "app", "1", "bridge"
                ),
                "https://example.com/bridge-1-py3-none-any.whl.metadata": make_metadata(
                    "bridge", "1", f"leaf>={minimum}"
                ),
                "https://example.com/leaf-3-py3-none-any.whl.metadata": make_metadata(
                    "leaf", "3", f"leaf{self_requirement}"
                ),
                "https://example.com/leaf-2-py3-none-any.whl.metadata": make_metadata(
                    "leaf", "2", requires_python=requires_python
                ),
                "https://example.com/leaf-1-py3-none-any.whl.metadata": make_metadata(
                    "leaf", "1"
                ),
            },
        )
        return resolve_with_coordinator(
            coordinator,
            [ResolveTarget.for_host_python("3.12.0")],
            [Requirement("app")],
        )

    @pytest.mark.parametrize("detailed", [False, True])
    def test_filtered_release_cause_survives_a_self_dependency(
        self, *, detailed: bool
    ) -> None:
        failed = self._self_dependency_result().target_results[0]
        assert not failed.success
        assert failed.error is not None
        report = error_message(failed.error).render(verbose=detailed)
        assert "leaf ==3 depends on leaf >=4" in report
        assert "leaf: no version in range supports Python 3.12" in report
        if detailed:
            assert "2 requires >=3.13" in report

        repaired = self._self_dependency_result(requires_python=None).target_results[0]
        assert repaired.success
        assert repaired.pins == {
            "app": Version("1"),
            "bridge": Version("1"),
            "leaf": Version("2"),
        }

    def test_disjoint_self_requirement_preserves_the_filtered_release_reason(
        self,
    ) -> None:
        failed = self._self_dependency_result(self_requirement="<2").target_results[0]

        assert failed.error is not None
        assert "leaf ==3 depends on leaf <2" in str(failed.error)
        assert "leaf: no version in range supports Python 3.12" in str(failed.error)

    def test_filtered_release_outside_the_failure_domain_is_not_reported(self) -> None:
        failed = self._self_dependency_result(minimum="3").target_results[0]
        assert not failed.success
        assert failed.error is not None
        reports = (str(failed.error), error_message(failed.error).render(verbose=True))
        for report in reports:
            assert "leaf ==3 depends on leaf >=4" in report
            assert "supports Python" not in report
            assert "2 requires >=3.13" not in report

    def test_constraint_does_not_hide_the_transitive_blocker(
        self, tmp_path: Path
    ) -> None:
        """A user constraint keeps the blocker reason, not a bare no-match.

        ``foo<2.0`` clips away foo's only versions, which each need
        ``lib==5.0`` and so conflict with ``app``'s ``lib==9.0``.  The
        constraint-attribution probe recomputes the blocker reason, so it
        must survive: the failure names the ``lib`` conflict rather than
        reporting "no version matches the requirement", which would point
        the user at a missing release that does not exist.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo", "app"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "3.0", "4.0"),
                "app": _index_wheels("app", "1.0"),
                "lib": _index_wheels("lib", "5.0", "9.0"),
            },
            metadata_by_version={
                "3.0": make_metadata("foo", "3.0", "lib==5.0"),
                "4.0": make_metadata("foo", "4.0", "lib==5.0"),
                "1.0": make_metadata("app", "1.0", "lib==9.0"),
                "5.0": make_metadata("lib", "5.0"),
                "9.0": make_metadata("lib", "9.0"),
            },
        )

        with _use_fetch_port(coordinator), pytest.raises(ResolutionError) as info:
            _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(constraints=("foo<2.0",)),
            )

        diagnostics = _diagnostics(info.value)
        assert "<VersionRange" not in diagnostics
        assert (
            "foo: every version in range needs lib in ==5.0, but the resolve chose"
            " lib 9.0" in diagnostics
        )
        assert "requires lib != 9.0" not in diagnostics
        assert "foo: no version matches the requirement" not in diagnostics

    def test_metadata_ban_outlives_the_scan_that_accepted_an_older_version(
        self, tmp_path: Path
    ) -> None:
        """A ban raised by a scan that succeeded still names its versions.

        ``foo`` 5.0/4.0/3.0 advertise a sidecar the index does not serve and
        have no sdist to fall back on, so the scan bans them and accepts 2.0.
        Backtracking then drops 2.0 and 1.0, leaving the ban to close the
        proof, and only it can say why those three versions went.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "5.0", "4.0", "3.0", "2.0", "1.0"),
                "lib": _index_wheels("lib", "6.0"),
            },
            metadata_by_version={
                "5.0": None,
                "4.0": None,
                "3.0": None,
                "2.0": make_metadata("foo", "2.0", "lib==9.9"),
                "1.0": make_metadata("foo", "1.0", "lib==9.8"),
                "6.0": make_metadata("lib", "6.0"),
            },
        )

        error = _resolve_failure(pyproject, coordinator)

        derivation = str(error).split("Diagnostics:")[0]
        diagnostics = _diagnostics(error)
        assert "no versions of foo" in derivation
        assert "foo: every version in range was rejected on its metadata" in diagnostics
        assert (
            "No metadata for foo==5.0: no PEP 658 metadata and no sdist"
            " available" in diagnostics
        )

    def test_a_sibling_requirement_does_not_bury_the_metadata_ban(
        self, tmp_path: Path
    ) -> None:
        """A generic reason recorded first still loses to the ban.

        ``bar`` 22.0 asks for ``foo>=6.0``, a range nothing matches, so ``foo``
        gets the bare "no version matches" line before its own scan bans
        5.0/4.0/3.0.  The failure closes on the ban, so that is what the
        diagnostic must report.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo", "bar"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "5.0", "4.0", "3.0", "2.0", "1.0"),
                "bar": _index_wheels("bar", "22.0", "21.0"),
                "lib": _index_wheels("lib", "6.0"),
            },
            metadata_by_version={
                "5.0": None,
                "4.0": None,
                "3.0": None,
                "2.0": make_metadata("foo", "2.0", "lib==9.9"),
                "1.0": make_metadata("foo", "1.0", "lib==9.8"),
                "22.0": make_metadata("bar", "22.0", "foo>=6.0"),
                "21.0": make_metadata("bar", "21.0"),
                "6.0": make_metadata("lib", "6.0"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert "foo: every version in range was rejected on its metadata" in diagnostics
        assert (
            "No metadata for foo==5.0: no PEP 658 metadata and no sdist"
            " available" in diagnostics
        )
        assert "foo: no version matches the requirement" not in diagnostics

    def test_bans_from_separate_scans_are_counted_together(
        self, tmp_path: Path
    ) -> None:
        """Every scan's ban reaches the diagnostic.

        ``foo`` 5.0 is unreadable and 4.0 is not, so the first scan bans one
        version; backtracking past 4.0 starts a second scan that bans 3.0.  The
        derivation carries a ban clause from each.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "5.0", "4.0", "3.0", "2.0"),
                "lib": _index_wheels("lib", "6.0"),
            },
            metadata_by_version={
                "5.0": None,
                "4.0": make_metadata("foo", "4.0", "lib==9.9"),
                "3.0": None,
                "2.0": make_metadata("foo", "2.0", "lib==9.8"),
                "6.0": make_metadata("lib", "6.0"),
            },
        )

        error = _resolve_failure(pyproject, coordinator)

        derivation = str(error).split("Diagnostics:")[0]
        diagnostics = _diagnostics(error)
        assert "no versions of foo <VersionRange '(4.0, +inf)'>" in derivation
        assert "no versions of foo <VersionRange '(2.0, 4.0)'>" in derivation
        assert "foo: every version in range was rejected on its metadata" in diagnostics
        assert (
            "No metadata for foo==5.0: no PEP 658 metadata and no sdist"
            " available" in diagnostics
        )
        assert (
            "No metadata for foo==3.0: no PEP 658 metadata and no sdist"
            " available" in diagnostics
        )

    def test_root_ban_outlives_the_scan_that_accepted_an_older_version(
        self, tmp_path: Path
    ) -> None:
        """A root ban remains visible after a scan accepts an older version."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo", "lib==9.0"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "5.0", "4.0"),
                "lib": _index_wheels("lib", "9.0", "8.0"),
                "other": _index_wheels("other", "6.0"),
            },
            metadata_by_version={
                "5.0": make_metadata("foo", "5.0", "lib==8.0"),
                "4.0": make_metadata("foo", "4.0", "other==7.0"),
                "9.0": make_metadata("lib", "9.0"),
                "8.0": make_metadata("lib", "8.0"),
                "6.0": make_metadata("other", "6.0"),
            },
        )

        error = _resolve_failure(pyproject, coordinator)

        derivation = str(error).split("Diagnostics:")[0]
        assert "lib" not in derivation

        diagnostics = _diagnostics(error)
        assert "<VersionRange" not in diagnostics
        assert (
            "foo: 5.0 needs lib in ==8.0, but your project requires lib ==9.0"
            in diagnostics
        )

    def test_an_unsatisfiable_ask_names_no_uninvolved_requirement(
        self, tmp_path: Path
    ) -> None:
        """An unrelated root constraint stays out of the failure report."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["app", "lib==9.0", "tool"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "app": _index_wheels("app", "5.0", "4.0"),
                "lib": _index_wheels("lib", "9.0", "8.0"),
                "tool": _index_wheels("tool", "1.0"),
            },
            metadata_by_version={
                "5.0": make_metadata("app", "5.0", "lib==8.0"),
                "4.0": make_metadata("app", "4.0"),
                "9.0": make_metadata("lib", "9.0"),
                "8.0": make_metadata("lib", "8.0"),
                "1.0": make_metadata("tool", "1.0", "app>=6.0"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert "app: no version matches the requirement" in diagnostics
        assert "lib" not in diagnostics

    def test_cutoff_filtered_sdist_is_not_reported_as_never_published(
        self, tmp_path: Path
    ) -> None:
        """An sdist the cutoff dropped is reported as filtered, not as absent.

        ``foo`` 1.0 publishes a sidecar-less wheel and an sdist uploaded
        after the cutoff, so the metadata ladder runs out of rungs.  Moving
        the cutoff is the repair, so a line saying no sdist exists would send
        the user to the index instead.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )

        wheel = make_wheel(
            "1.0", package="foo", has_metadata=False, upload_time="2026-01-01T00:00:00Z"
        )
        sdist = make_sdist("1.0", package="foo", upload_time="2026-01-20T00:00:00Z")
        coordinator = make_coordinator(listings={"foo": [wheel, sdist]})

        with _use_fetch_port(coordinator), pytest.raises(ResolutionError) as info:
            _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(
                    uploaded_prior_to=datetime(2026, 1, 10, tzinfo=timezone.utc)
                ),
            )

        diagnostics = _diagnostics(info.value)
        assert (
            "foo: uploaded-prior-to excluded the sdist nab needed for metadata"
            in diagnostics
        )

    def test_cutoff_attribution_survives_a_look_ahead_blocker(
        self, tmp_path: Path
    ) -> None:
        """A filtered sdist and a dependency blocker remain distinct causes."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo", "bar==1.0"]\n',
            encoding="utf-8",
        )

        uploaded = "2026-01-01T00:00:00Z"
        foo_sdist = make_sdist("1.0", package="foo", upload_time="2026-01-20T00:00:00Z")

        def resolve(cutoff: datetime | None, *, readable_sdist: bool) -> ResolveResult:
            coordinator = make_coordinator(
                listings={
                    "foo": [
                        make_wheel("2.0", package="foo", upload_time=uploaded),
                        make_wheel(
                            "1.0",
                            package="foo",
                            has_metadata=False,
                            upload_time=uploaded,
                        ),
                        foo_sdist,
                    ],
                    "bar": [
                        make_wheel(version, package="bar", upload_time=uploaded)
                        for version in ("1.0", "2.0")
                    ],
                },
                metadata_by_version={
                    "2.0": make_metadata("foo", "2.0", "bar==2.0"),
                    "1.0": make_metadata("bar", "1.0"),
                },
                sdist_pkg_info=make_metadata("foo", "1.0") if readable_sdist else None,
                sdist_pyproject_toml=(
                    '[project]\nname = "foo"\nversion = "1.0"\ndependencies = []\n'
                    if readable_sdist
                    else None
                ),
                range_result=RangeMetadataResult(None, RangeOutcome.UNSUPPORTED),
            )
            with _use_fetch_port(coordinator):
                return _resolved(
                    pyproject,
                    python_version="3.12.0",
                    inputs=ResolveInputs(uploaded_prior_to=cutoff),
                )

        with pytest.raises(ResolutionError) as info:
            resolve(datetime(2026, 1, 10, tzinfo=timezone.utc), readable_sdist=True)

        assert (
            "foo: some versions in range are blocked by bar; uploaded-prior-to"
            in str(info.value)
        )
        assert 'try: set packages."foo".uploaded-prior-to = false' in str(info.value)
        verbose = error_message(info.value).render(verbose=True)
        assert "needs bar in ==2.0" in verbose
        assert "the uploaded-prior-to cutoff" in verbose

        assert _pins(resolve(None, readable_sdist=True))["foo"] == Version("1.0")

        with pytest.raises(ResolutionError) as unreadable:
            resolve(None, readable_sdist=False)

        assert "rejected on its metadata" in str(unreadable.value)
        assert "uploaded-prior-to" not in str(unreadable.value)
        assert "no readable PKG-INFO" in error_message(unreadable.value).render(
            verbose=True
        )

    def test_filtered_zip_sdist_suggests_admission(self, tmp_path: Path) -> None:
        """A wheel without metadata can use its ZIP sibling after admission."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )

        wheel = make_wheel("1.0", package="foo", has_metadata=False)
        sdist = SdistFile(
            filename="foo-1.0.zip",
            url="https://example.com/foo-1.0.zip",
            version="1.0",
            requires_python=None,
            upload_time=None,
        )
        coordinator = make_coordinator()
        coordinator.index.store_listing("foo", [wheel, sdist])

        error = _resolve_failure(pyproject, coordinator)

        diagnostics = _diagnostics(error)

        assert (
            "foo: allow-zip-sdists excluded the sdist nab needed for metadata"
            in diagnostics
        )
        assert "allow-zip-sdists = false excluded foo-1.0.zip" in diagnostics
        assert 'packages."foo".allow-zip-sdists = true' in str(error)
        assert coordinator.calls_to("request_sdist") == []

    def test_a_resolve_that_survives_the_ladder_never_walks_the_listing(
        self, tmp_path: Path
    ) -> None:
        """The listing walk is a failure-path cost and stays off a resolve that works.

        ``foo`` 2.0 runs the ladder out of rungs, look-ahead takes that as a
        rejection, and 1.0 pins.  Naming the rung that took 2.0's sdist would
        mean walking the whole listing for a sentence nobody reads.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "foo": [
                    make_wheel(
                        "2.0",
                        package="foo",
                        has_metadata=False,
                        upload_time="2026-01-01T00:00:00Z",
                    ),
                    make_sdist(
                        "2.0", package="foo", upload_time="2030-01-01T00:00:00Z"
                    ),
                    make_wheel(
                        "1.0", package="foo", upload_time="2026-01-01T00:00:00Z"
                    ),
                ]
            },
            metadata_by_version={"1.0": make_metadata("foo", "1.0")},
        )

        with (
            patch.object(
                Provider,
                "diagnose_listing",
                autospec=True,
                side_effect=Provider.diagnose_listing,
            ) as diagnose_listing,
            _use_fetch_port(coordinator),
        ):
            result = _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(
                    uploaded_prior_to=datetime(2026, 5, 1, tzinfo=timezone.utc)
                ),
            )

        assert _pins(result) == {"foo": Version("1.0")}
        diagnose_listing.assert_not_called()

    def test_blocker_diagnostics_render_readable_ranges(self, tmp_path: Path) -> None:
        """Blocker diagnostics render declared ranges, not the debug repr.

        ``c`` declares ``b==1.0`` while the project requires ``b>=2``, so
        look-ahead rejects every ``c`` candidate against the root requirement.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["b>=2", "c"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "b": _index_wheels("b", "1.0", "2.0"),
                "c": _index_wheels("c", "5.0", "6.0"),
            },
            metadata_by_version={
                "1.0": make_metadata("b", "1.0"),
                "2.0": make_metadata("b", "2.0"),
                "5.0": make_metadata("c", "5.0", "b==1.0"),
                "6.0": make_metadata("c", "6.0", "b==1.0"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert "<VersionRange" not in diagnostics
        assert "AFTER_LOCALS" not in diagnostics
        assert (
            "c: every version in range needs b in ==1.0, but your project requires b >=2"
        ) in diagnostics

    def test_blocker_diagnostics_spell_each_declared_range(
        self, tmp_path: Path
    ) -> None:
        """A blocker line reads as requirements when the pins disagree.

        ``a`` 7.0 pins ``c==1.0`` and 7.1 pins ``c==2.0``, a union no
        specifier set spells, so the line states the two pins one by one.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["a", "b"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "a": _index_wheels("a", "7.0", "7.1"),
                "b": _index_wheels("b", "8.0"),
                "c": _index_wheels("c", "1.0", "2.0", "3.0"),
            },
            metadata_by_version={
                "7.0": make_metadata("a", "7.0", "c==1.0"),
                "7.1": make_metadata("a", "7.1", "c==2.0"),
                "8.0": make_metadata("b", "8.0", "c==3.0"),
                "1.0": make_metadata("c", "1.0"),
                "2.0": make_metadata("c", "2.0"),
                "3.0": make_metadata("c", "3.0"),
            },
        )

        diagnostics = _diagnostics(_resolve_failure(pyproject, coordinator))

        assert "<VersionRange" not in diagnostics
        assert "AFTER_LOCALS" not in diagnostics
        assert (
            "a: every version in range needs c in ==2.0 or ==1.0, but the resolve chose c 3.0"
        ) in diagnostics

    def test_derivation_renders_readable_ranges(self, tmp_path: Path) -> None:
        """The derivation and diagnostics state ranges as requirements.

        ``a`` and ``b`` pin ``c`` at different versions, so the term the report
        carries for ``b`` is the widened complement of ``b``'s pin.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["a", "b"]\n',
            encoding="utf-8",
        )

        coordinator = make_coordinator(
            listings={
                "a": _index_wheels("a", "7.0"),
                "b": _index_wheels("b", "8.0"),
                "c": _index_wheels("c", "1.0", "2.0"),
            },
            metadata_by_version={
                "7.0": make_metadata("a", "7.0", "c==1.0"),
                "8.0": make_metadata("b", "8.0", "c==2.0"),
                "1.0": make_metadata("c", "1.0"),
                "2.0": make_metadata("c", "2.0"),
            },
        )

        error = _resolve_failure(pyproject, coordinator)

        derivation = str(error).split("Diagnostics:")[0]
        assert derivation.splitlines() == [
            "because all versions of a depend on c ==1.0",
            "because all versions of b are incompatible with c <=1.0",
            "so all versions of a and all versions of b",
            "because your project depends on b",
            "so all versions of a",
            "because your project depends on a",
            "so your project's requirements cannot be satisfied",
            "",
        ]


class TestConflictingRootRequirements:
    def test_both_requirements_are_named(self, tmp_path: Path) -> None:
        """Two requirements on one package each get their own line."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo>1.0", "foo==1.0"]\n',
            encoding="utf-8",
        )
        coordinator = make_coordinator(
            listings={"foo": _index_wheels("foo", "1.0", "2.0")},
            metadata_by_version={
                "1.0": make_metadata("foo", "1.0"),
                "2.0": make_metadata("foo", "2.0"),
            },
        )

        error = _resolve_failure(pyproject, coordinator)

        lines = str(error).splitlines()
        named = [line for line in lines if "your project depends on foo" in line]
        assert len(named) == 2
        assert not any("empty" in line for line in lines)

    def test_conflicting_constraints_still_fail_before_the_solve(
        self, tmp_path: Path
    ) -> None:
        """Constraints are not root clauses, so their fold stays pre-checked."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )
        coordinator = make_coordinator(
            listings={"foo": _index_wheels("foo", "1.0", "2.0")},
            metadata_by_version={
                "1.0": make_metadata("foo", "1.0"),
                "2.0": make_metadata("foo", "2.0"),
            },
        )

        with (
            _use_fetch_port(coordinator),
            pytest.raises(ResolutionError, match="conflicting constraints"),
        ):
            _resolved(
                pyproject,
                python_version="3.12.0",
                inputs=ResolveInputs(constraints=("foo<1.0", "foo>2.0")),
            )


def _tuple_for_python(python_version: str) -> ResolveTarget:
    """Build a linux_x86_64 target for ``python_version``.

    Only the marker environment matters for the group pre-pass, so the
    platform axis is held constant and the python axis varies; the
    label encodes the python version so a conflict message can be
    asserted against it.
    """
    return ResolveTarget.for_declared(
        python_version=python_version,
        spec=PlatformSpec("linux_x86_64"),
    )


class TestCheckGroupDisjointnessAcrossTuples:
    """``check_group_disjointness_across_tuples`` runs the per-group
    range check under each tuple's marker environment and raises early
    when any tuple shows an empty intersection."""

    def test_conflict_gated_to_some_tuples_names_them(self) -> None:
        """A marker-gated conflict names only the tuples it holds on.

        ``foo<2`` is live only on the 3.10 tuple; ``foo>=2`` is live
        everywhere.  The intersection is empty on 3.10 and full on
        3.12, so the message names the 3.10 tuple and not the 3.12 one.
        """
        per_group = {
            "a": [Requirement("foo<2 ; python_version < '3.11'")],
            "b": [Requirement("foo>=2")],
        }
        tuples = [_tuple_for_python("3.10"), _tuple_for_python("3.12")]
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, tuples)
        message = str(info.value)
        assert "'a'" in message
        assert "'b'" in message
        assert "foo" in message
        assert "py310-linux_x86_64" in message
        assert "py312-linux_x86_64" not in message

    def test_project_groups_can_conflict_in_a_later_patch_slice(
        self, tmp_path: Path
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text(
            "[project]\nname = 'app'\nversion = '1'\n"
            "[dependency-groups]\n"
            "docs = ['demo==1']\n"
            """test = ["demo==2; python_full_version >= '3.12.4'"]\n""",
            encoding="utf-8",
        )
        target = _tuple_for_python("3.12")

        with pytest.raises(ResolutionError, match=r"groups 'docs' and 'test' conflict"):
            plan_project_inputs(
                project, ResolveInputs(), [target], groups=("docs", "test")
            )

    def test_group_check_keeps_an_existing_patch_floor(self) -> None:
        target = _tuple_for_python("3.12").with_micro_slice(
            "3.12.4", ('python_full_version >= "3.12.4"',)
        )
        per_group = {
            "docs": [Requirement("demo==1")],
            "test": [Requirement('demo==2; python_full_version < "3.12.4"')],
        }

        check_group_disjointness(per_group, [target])

    def test_group_check_can_split_an_existing_patch_interval(self) -> None:
        target = _tuple_for_python("3.12").with_micro_slice(
            "3.12.4", ('python_full_version >= "3.12.4"',)
        )
        per_group = {
            "docs": [Requirement("demo==1")],
            "test": [Requirement('demo==2; python_full_version >= "3.12.6"')],
        }

        with pytest.raises(ResolutionError, match="pf3126"):
            check_group_disjointness(per_group, [target])

    def test_group_check_keeps_a_slice_for_public_builds(self) -> None:
        target = _tuple_for_python("3.12").with_micro_slice(
            "3.12.0", ('"+" not in python_full_version',)
        )
        per_group = {
            "docs": [Requirement("demo==1")],
            "test": [Requirement('demo==2; "+" in python_full_version')],
        }

        check_group_disjointness(per_group, [target])

    def test_conflict_on_all_tuples_names_all(self) -> None:
        """An unconditional conflict names every targeted tuple."""
        per_group = {
            "a": [Requirement("foo<2")],
            "b": [Requirement("foo>=2")],
        }
        tuples = [_tuple_for_python("3.10"), _tuple_for_python("3.12")]
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, tuples)
        message = str(info.value)
        assert "py310-linux_x86_64" in message
        assert "py312-linux_x86_64" in message

    def test_no_conflict_is_silent(self) -> None:
        """Compatible groups across all tuples raise nothing."""
        per_group = {
            "a": [Requirement("foo>=1")],
            "b": [Requirement("foo<5")],
        }
        tuples = [_tuple_for_python("3.10"), _tuple_for_python("3.12")]
        check_group_disjointness(per_group, tuples)

    def test_single_group_that_cannot_hold_names_its_tuples(self) -> None:
        """A self-contradictory group is named per tuple, like a pair."""
        per_group = {"a": [Requirement("foo<2"), Requirement("foo>=2")]}
        tuples = [_tuple_for_python("3.10"), _tuple_for_python("3.12")]
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, tuples)
        assert str(info.value) == (
            "Dependency group 'a' has conflicting requirements on 'foo'"
            " for tuple(s) py310-linux_x86_64, py312-linux_x86_64:"
            " foo<2, foo>=2."
        )

    def test_empty_mapping_is_noop(self) -> None:
        tuples = [_tuple_for_python("3.12")]
        check_group_disjointness({}, tuples)

    def test_three_groups_names_only_conflicting_pair(self) -> None:
        """With three groups, the message names the conflicting pair only."""
        per_group = {
            "a": [Requirement("foo<2")],
            "b": [Requirement("foo>=2")],
            "c": [Requirement("bar>=1")],
        }
        tuples = [_tuple_for_python("3.12")]
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, tuples)
        message = str(info.value)
        assert "'a'" in message
        assert "'b'" in message
        assert "'c'" not in message

    def test_message_sorts_group_names(self) -> None:
        """Group names print sorted, not in insertion order."""
        per_group = {
            "b": [Requirement("foo>=2")],
            "a": [Requirement("foo<2")],
        }
        tuples = [_tuple_for_python("3.12")]
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, tuples)
        message = str(info.value)
        assert message.index("'a'") < message.index("'b'")

    def test_tuple_labels_sorted_in_message(self) -> None:
        """Affected tuple labels appear in sorted order.

        The tuples are passed newest-first; the message must still list
        the labels in sorted order so the diagnostic is deterministic
        regardless of matrix ordering.
        """
        per_group = {
            "a": [Requirement("foo<2")],
            "b": [Requirement("foo>=2")],
        }
        tuples = [_tuple_for_python("3.12"), _tuple_for_python("3.10")]
        with pytest.raises(ResolutionError) as info:
            check_group_disjointness(per_group, tuples)
        message = str(info.value)
        assert message.index("py310-linux_x86_64") < message.index("py312-linux_x86_64")


class TestResolveUniversalPyprojectGroupConflict:
    @pytest.mark.parametrize(
        ("requirement", "conflicting_targets"),
        [
            pytest.param(
                "foo<2 ; python_version < '3.12'",
                ("py311-linux_x86_64",),
                id="one-target",
            ),
            pytest.param(
                "foo<2",
                ("py312-linux_x86_64", "py311-linux_x86_64"),
                id="both-targets",
            ),
        ],
    )
    def test_conflict_raises_before_index_requests(
        self,
        tmp_path: Path,
        requirement: str,
        conflicting_targets: tuple[str, ...],
        respx_mock: respx.MockRouter,
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            f'a = ["{requirement}"]\n'
            'b = ["foo>=2"]\n',
            encoding="utf-8",
        )
        targets = Matrix(
            python=">=3.11,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
        ).expand()

        with pytest.raises(ResolutionError) as info:
            resolve_for_targets(
                pyproject, HttpxAsyncTransport(), groups=["a", "b"], targets=targets
            )

        message = str(info.value)
        assert "Dependency groups" in message
        assert "'a'" in message
        assert "'b'" in message
        assert "foo" in message
        assert (
            tuple(t.label for t in targets if t.label in message) == conflicting_targets
        )
        assert not respx_mock.calls

    @pytest.mark.parametrize(
        ("groups", "expected_pins"),
        [
            pytest.param(
                ("a", "b"), {"base": Version("1"), "foo": Version("2")}, id="two-groups"
            ),
            pytest.param(
                ("a",), {"base": Version("1"), "foo": Version("3")}, id="one-group"
            ),
            pytest.param((), {"base": Version("1")}, id="no-groups"),
        ],
    )
    def test_compatible_selection_resolves_on_every_target(
        self, tmp_path: Path, groups: tuple[str, ...], expected_pins: dict[str, Version]
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\nname = "x"\ndependencies = ["base"]\n'
            "[dependency-groups]\n"
            'a = ["foo>=1"]\n'
            'b = ["foo<3"]\n',
            encoding="utf-8",
        )
        index = tmp_path / "wheels"
        index.mkdir()
        for name, version in (("base", "1"), ("foo", "1"), ("foo", "2"), ("foo", "3")):
            make_installable_wheel(
                index / f"{name}-{version}-py3-none-any.whl", name, version
            )
        targets = Matrix(
            python=">=3.11,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
        ).expand()

        result = resolve_for_targets(
            project,
            HttpxAsyncTransport(),
            groups=groups,
            targets=targets,
            inputs=ResolveInputs(indexes=(IndexConfig("wheels", index.as_uri()),)),
            offline=True,
        )

        assert [
            target_result.target.label for target_result in result.target_results
        ] == [target.label for target in targets]
        result.raise_for_failure()
        assert all(
            target_result.pins == expected_pins
            for target_result in result.target_results
        )


def _index_wheels(name: str, *versions: str) -> list[WheelFile]:
    return [make_wheel(version, package=name) for version in versions]


def _write_members(
    tmp_path: Path, members: Mapping[str, str]
) -> tuple[LocalSource, ...]:
    """Write each member's project and declare its directory as a local source."""
    sources = []
    for name, body in members.items():
        member = tmp_path / name
        member.mkdir()
        (member / "pyproject.toml").write_text(body, encoding="utf-8")
        sources.append(LocalSource(name, str(member)))

    return tuple(sources)


class TestLocalSourceExtrasMarkers:
    """Local sources honor extras, dependency markers and version requirements."""

    @staticmethod
    def _resolve(
        tmp_path: Path,
        root_body: str,
        members: dict[str, str],
        coordinator: FakeFetchPort,
        python_version: str,
    ) -> ResolveResult:
        """Resolve the root and check its lock retains each local source tree."""
        project = tmp_path / "pyproject.toml"
        project.write_text(root_body, encoding="utf-8")
        inputs = ResolveInputs(local_sources=_write_members(tmp_path, members))

        with _use_fetch_port(coordinator):
            result = _resolved(project, python_version=python_version, inputs=inputs)

        (target_result,) = result.target_results
        lock = target_result.require_lock()
        assert {name: pin.version for name, pin in lock.pins.items()} == {
            name: str(version) for name, version in target_result.pins.items()
        }

        for name in members:
            pin = lock.pins[name]
            assert isinstance(pin, LocalPin)
            assert pin.path == str((tmp_path / name).resolve())

        return result

    _ROOT_FOO_GPU = '[project]\nname = "proj"\ndependencies = ["foo[gpu]"]\n'

    def test_extra_pulls_its_dependency(self, tmp_path: Path) -> None:
        coordinator = make_coordinator(
            listings={"bar": _index_wheels("bar", "2.0", "3.0")},
            auto_metadata=True,
        )
        result = self._resolve(
            tmp_path,
            self._ROOT_FOO_GPU,
            {
                "foo": '[project]\nname = "foo"\nversion = "1.0"\n'
                '[project.optional-dependencies]\ngpu = ["bar>=2"]\n',
            },
            coordinator,
            "3.12.0",
        )
        assert _pins(result) == {"foo": Version("1.0"), "bar": Version("3.0")}

    @pytest.mark.parametrize(
        ("python_version", "expects_bar"),
        [("3.12.0", True), ("3.9.0", False)],
    )
    def test_extra_dependency_marker_gated_by_target(
        self, tmp_path: Path, python_version: str, expects_bar: bool
    ) -> None:
        coordinator = make_coordinator(
            listings={"bar": _index_wheels("bar", "2.0")}, auto_metadata=True
        )
        result = self._resolve(
            tmp_path,
            self._ROOT_FOO_GPU,
            {
                "foo": '[project]\nname = "foo"\nversion = "1.0"\n'
                "[project.optional-dependencies]\n"
                "gpu = [\"bar ; python_version >= '3.11'\"]\n",
            },
            coordinator,
            python_version,
        )
        expected = {"foo": Version("1.0")}
        if expects_bar:
            expected["bar"] = Version("2.0")
        assert _pins(result) == expected

    @pytest.mark.parametrize(
        ("python_version", "expects_bar"),
        [("3.9.0", True), ("3.12.0", False)],
    )
    def test_local_dependency_marker_gated_by_target(
        self, tmp_path: Path, python_version: str, expects_bar: bool
    ) -> None:
        coordinator = make_coordinator(
            listings={"bar": _index_wheels("bar", "1.0")}, auto_metadata=True
        )

        result = self._resolve(
            tmp_path,
            '[project]\nname = "proj"\ndependencies = ["foo"]\n',
            {
                "foo": '[project]\nname = "foo"\nversion = "1.0"\n'
                "dependencies = [\"bar ; python_version < '3.10'\"]\n",
            },
            coordinator,
            python_version,
        )
        expected = {"foo": Version("1.0")}
        if expects_bar:
            expected["bar"] = Version("1.0")
        assert _pins(result) == expected

    def test_version_mismatch_is_unsat_not_a_wrong_pin(self, tmp_path: Path) -> None:
        coordinator = make_coordinator(listings={})

        with pytest.raises(ResolutionError):
            self._resolve(
                tmp_path,
                '[project]\nname = "proj"\ndependencies = ["foo>=2.0"]\n',
                {"foo": '[project]\nname = "foo"\nversion = "1.0"\n'},
                coordinator,
                "3.12.0",
            )


# A real linux CPython 3.12.3, the kind of interpreter a lock resolved for
# ``python = "3.12"`` has to install on.
_PY312_ENV: dict[str, str] = {
    "implementation_name": "cpython",
    "os_name": "posix",
    "platform_machine": "x86_64",
    "platform_python_implementation": "CPython",
    "platform_system": "Linux",
    "python_full_version": "3.12.3",
    "python_version": "3.12",
    "sys_platform": "linux",
}


_LINUX_312 = ResolveTarget.for_declared(
    python_version="3.12", spec=PlatformSpec("linux_x86_64")
)

_PYPY_312 = ResolveTarget.for_declared(
    python_version="3.12", spec=PlatformSpec("linux_x86_64"), implementation="pypy"
)


class TestLockDeclaresItsEnvironment:
    """A single-environment lock declares the environment it was resolved
    for.  Every dependency whose marker was False here was dropped, so an
    installer that answers one of those markers differently needs a
    different package set: PEP 751 ``environments`` refuses it.
    """

    _INPUTS: ClassVar[ResolveInputs] = ResolveInputs(build_policy=BuildPolicy.NEVER)

    @staticmethod
    def _resolve(
        tmp_path: Path,
        body: str,
        coordinator: FakeFetchPort,
        *,
        inputs: ResolveInputs = _INPUTS,
        target: ResolveTarget = _LINUX_312,
    ) -> LockInput:
        """Resolve ``body`` for one declared target and build its lock input."""
        path = tmp_path / "pyproject.toml"
        path.write_text(body, encoding="utf-8")

        with _use_fetch_port(coordinator):
            result = _resolved(path, targets=(target,), inputs=inputs)

        return build_lock_input(result, inputs=inputs)

    _PYPROJECT = '[project]\nname = "proj"\ndependencies = ["foo"]\n'

    @staticmethod
    def _coordinator(requires_dist: str = "") -> FakeFetchPort:
        return make_coordinator(
            _index_wheels("foo", "1.0"),
            package="foo",
            metadata_text=(
                "Metadata-Version: 2.1\nName: foo\nVersion: 1.0\n" + requires_dist
            ),
        )

    def test_the_three_axes_are_always_declared(self, tmp_path: Path) -> None:
        lock_input = self._resolve(tmp_path, self._PYPROJECT, self._coordinator())
        (environment,) = lock_input.environments
        assert str(environment) == (
            'python_version == "3.12" and sys_platform == "linux"'
            ' and platform_machine == "x86_64"'
        )

    def test_a_dependency_marker_declares_its_variable(self, tmp_path: Path) -> None:
        """tqdm's ``colorama ; platform_system == "Windows"`` is the real case."""
        lock_input = self._resolve(
            tmp_path,
            self._PYPROJECT,
            self._coordinator(
                'Requires-Dist: colorama ; platform_system == "Windows"\n'
            ),
        )
        (environment,) = lock_input.environments
        assert 'platform_system == "Linux"' in str(environment)
        assert "colorama" not in _locked(lock_input)

    def test_a_root_requirement_marker_declares_its_variable(
        self, tmp_path: Path
    ) -> None:
        """Root markers are evaluated before the provider exists."""
        body = self._PYPROJECT.replace(
            'dependencies = ["foo"]',
            'dependencies = ["foo", "winonly; os_name == \'nt\'"]',
        )
        lock_input = self._resolve(tmp_path, body, self._coordinator())
        (environment,) = lock_input.environments
        assert 'os_name == "posix"' in str(environment)

    def test_a_constraint_marker_declares_its_variable(self, tmp_path: Path) -> None:
        lock_input = self._resolve(
            tmp_path,
            self._PYPROJECT,
            self._coordinator(),
            inputs=self._INPUTS.replace(
                constraints=("foo<9; implementation_name == 'cpython'",)
            ),
        )

        (environment,) = lock_input.environments
        assert 'implementation_name == "cpython"' in str(environment)

    def test_an_unboundable_marker_warns_and_stays_undeclared(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A kernel-versioned marker names one machine; the lock cannot bound it."""
        with caplog.at_level(logging.WARNING, logger="nab_project.resolve"):
            lock_input = self._resolve(
                tmp_path,
                self._PYPROJECT,
                self._coordinator('Requires-Dist: bar ; platform_release >= "5.10"\n'),
            )
        (environment,) = lock_input.environments
        assert "platform_release" not in str(environment)
        assert "platform_release" in caplog.text

    def test_pypy_implementation_version_marker_warns_and_stays_undeclared(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """PyPy reports 7.3.x there, not its Python level, so the synthetic
        value cannot be bounded; the lock leaves the axis open and warns.
        """
        with caplog.at_level(logging.WARNING, logger="nab_project.resolve"):
            lock_input = self._resolve(
                tmp_path,
                self._PYPROJECT,
                self._coordinator(
                    'Requires-Dist: bar ; implementation_version >= "7.3"\n'
                ),
                target=_PYPY_312,
            )

        (environment,) = lock_input.environments
        assert "implementation_version" not in str(environment)
        assert "bar" not in _locked(lock_input)
        assert "implementation_version" in caplog.text
        real_pypy = {
            **_PY312_ENV,
            "implementation_name": "pypy",
            "platform_python_implementation": "PyPy",
            "implementation_version": "7.3.17",
            "python_full_version": "3.12.9",
        }
        assert Marker(str(environment)).evaluate(real_pypy)

    def test_a_pypy_target_without_the_axis_declares_and_does_not_warn(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A non-CPython resolve that never reads implementation_version keeps
        its ordinary declaration and raises no axis warning.
        """
        with caplog.at_level(logging.WARNING, logger="nab_project.resolve"):
            lock_input = self._resolve(
                tmp_path,
                self._PYPROJECT,
                self._coordinator('Requires-Dist: bar ; sys_platform == "win32"\n'),
                target=_PYPY_312,
            )

        (environment,) = lock_input.environments
        assert 'sys_platform == "linux"' in str(environment)
        assert "bar" not in _locked(lock_input)
        assert "implementation_version" not in caplog.text

    def test_a_uniform_full_version_marker_leaves_a_plain_row(
        self, tmp_path: Path
    ) -> None:
        """A ``3.12`` minor is a micro interval, but ``<= "3.11.0a6"`` reads the
        same (false) on every real 3.12, so it names no in-minor boundary.  The
        minor is not split, ``tomli`` is dropped, and the row is the plain minor
        with no ``python_full_version`` clause.
        """
        lock_input = self._resolve(
            tmp_path,
            self._PYPROJECT,
            self._coordinator(
                'Requires-Dist: tomli ; python_full_version <= "3.11.0a6"\n'
            ),
        )
        (environment,) = lock_input.environments
        assert "python_full_version" not in str(environment)
        assert str(environment) == (
            'python_version == "3.12" and sys_platform == "linux"'
            ' and platform_machine == "x86_64"'
        )
        assert "tomli" not in _locked(lock_input)
        assert Marker(str(environment)).evaluate(_PY312_ENV)

    def test_patch_slice_reuses_the_choice_from_its_representative(self) -> None:
        port = make_release_coordinator(
            [
                ("app", "2", False, ["lib"]),
                ("app", "1", False, []),
                ("lib", "1", False, ["missing"]),
                ("late", "1", False, []),
            ]
        )
        requirements = [
            Requirement("app"),
            Requirement('late; python_full_version >= "3.12.4"'),
        ]

        result = resolve_with_coordinator(port, [_LINUX_312], requirements)
        result.raise_for_failure()
        below, above = result.target_results

        assert below.pins == {"app": Version("1")}
        assert below.conflicts == 0
        assert above.pins == {"app": Version("1"), "late": Version("1")}

    def test_a_marker_that_splits_the_micros_resolves_each_side(
        self, tmp_path: Path
    ) -> None:
        """A micro that changes the pins splits the minor into two slices.

        ``foo`` needs ``bar`` only on 3.12.4 and up, so the minor cannot be
        declared by how ``3.12.0`` read the clause: that would exclude every
        real 3.12.  The engine resolves one slice per side of the boundary, each
        with its own environment row and pins, and ``bar`` joins only the upper
        slice.
        """
        coordinator = make_coordinator(
            listings={
                "foo": _index_wheels("foo", "1.0"),
                "bar": _index_wheels("bar", "2.0"),
            },
            metadata_by_version={
                "1.0": (
                    "Metadata-Version: 2.1\nName: foo\nVersion: 1.0\n"
                    'Requires-Dist: bar ; python_full_version >= "3.12.4"\n'
                ),
                "2.0": "Metadata-Version: 2.1\nName: bar\nVersion: 2.0\n",
            },
        )
        lock_input = self._resolve(tmp_path, self._PYPROJECT, coordinator)

        below = lock_input.targets["py312-linux_x86_64-pf3120"]
        above = lock_input.targets["py312-linux_x86_64-pf3124"]
        assert set(below.pins) == {"foo"}
        assert set(above.pins) == {"foo", "bar"}

        rows = lock_input.environments
        assert len(rows) == 2
        for version, expected in [
            ("3.12.1", below),
            ("3.12.4rc1", below),
            ("3.12.4", above),
            ("3.12.5", above),
        ]:
            env = {**_PY312_ENV, "python_full_version": version}
            assert sum(row.evaluate(env) for row in rows) == 1
            assert Marker(expected.target.environment_marker_string).evaluate(env)


def _pylock_markers(pylock: Pylock) -> dict[str, str | None]:
    """Each emitted package's marker text, or ``None`` where it carries none."""
    return {
        str(pkg.name): str(pkg.marker) if pkg.marker else None
        for pkg in pylock.packages
    }


def _pylock_selected(
    pylock: Pylock,
    *,
    extras: Collection[str] | None = None,
    dependency_groups: Collection[str] | None = None,
) -> set[str]:
    """Return package names for an install, preserving default group selection."""
    selected = pylock.select(extras=extras, dependency_groups=dependency_groups)
    return {str(pkg.name) for pkg, _ in selected}


class TestExtraAndGroupMembershipMarkers:
    """A selected extra or group marks only the packages it reaches.

    End to end from ``pyproject.toml`` to the emitted lock.  PEP 751
    defaults an install to no extras and to ``default-groups``, so a
    package a selection alone pulls in has to carry ``'name' in extras``
    / ``'name' in dependency_groups``.
    """

    _MEMBERS: ClassVar[dict[str, str]] = {
        "core": '[project]\nname = "core"\nversion = "1.0"\n',
        "mytool": '[project]\nname = "mytool"\nversion = "2.0"\n'
        'dependencies = ["subtool"]\n',
        "mydev": '[project]\nname = "mydev"\nversion = "3.0"\n',
        "subtool": '[project]\nname = "subtool"\nversion = "4.0"\n',
    }

    _ROOT = (
        '[project]\nname = "app"\nversion = "1.0"\ndependencies = ["core"]\n'
        '[project.optional-dependencies]\ncli = ["mytool"]\n'
        '[dependency-groups]\ndev = ["mydev"]\n'
    )

    @staticmethod
    def _lock(
        tmp_path: Path,
        *,
        extras: tuple[str, ...] = (),
        groups: tuple[str, ...] = (),
        root: str = _ROOT,
        members: Mapping[str, str] = _MEMBERS,
        inputs: ResolveInputs | None = None,
        targets: Sequence[ResolveTarget] | None = None,
    ) -> Pylock:
        """Lock the root against the local projects given by ``members``."""
        path = tmp_path / "pyproject.toml"
        path.write_text(root, encoding="utf-8")
        sources = _write_members(tmp_path, members)
        settings = ResolveInputs() if inputs is None else inputs
        inputs = settings.replace(local_sources=sources)

        with _use_fetch_port(make_coordinator([])):
            result = _resolved(
                path,
                inputs=inputs,
                extras=extras,
                groups=groups,
                targets=targets,
            )

        pylock = build_pylock(
            build_lock_input(
                result,
                inputs=inputs,
                extras=extras,
                dependency_groups=groups,
            ),
            lock_dir=tmp_path,
        )
        pylock.validate()
        return pylock

    def test_extra_only_package_carries_extras_membership(self, tmp_path: Path) -> None:
        pylock = self._lock(tmp_path, extras=("cli",), groups=("dev",))

        assert _pylock_markers(pylock) == {
            "core": None,
            "mydev": '"dev" in dependency_groups',
            "mytool": '"cli" in extras',
            "subtool": '"cli" in extras',
        }

    def test_default_install_skips_extra_and_group_packages(
        self, tmp_path: Path
    ) -> None:
        """The spec's default install context has empty extras and groups."""
        pylock = self._lock(tmp_path, extras=("cli",), groups=("dev",))

        assert _pylock_selected(pylock) == {"core"}
        assert _pylock_selected(pylock, extras=["cli"]) == {"core", "mytool", "subtool"}
        assert _pylock_selected(pylock, dependency_groups=["dev"]) == {"core", "mydev"}
        assert _pylock_selected(pylock, extras=["cli"], dependency_groups=["dev"]) == {
            "core",
            "mydev",
            "mytool",
            "subtool",
        }

    def test_a_group_can_be_selected_without_the_project_dependencies(
        self, tmp_path: Path
    ) -> None:
        """What naming them buys: a lock can be asked for one group.

        The project's own dependencies answer to their own group name, so
        an installer asked for ``dev`` alone gets the group and nothing
        else.  Naming groups replaces the defaults rather than adding to
        them, so an install that wants both asks for both.
        """
        pylock = self._lock(
            tmp_path,
            extras=("cli",),
            groups=("dev",),
            inputs=ResolveInputs(base_group="default"),
        )

        assert _pylock_markers(pylock) == {
            "core": '"default" in dependency_groups',
            "mydev": '"dev" in dependency_groups',
            "mytool": '"cli" in extras',
            "subtool": '"cli" in extras',
        }

        assert _pylock_selected(pylock, dependency_groups=["dev"]) == {"mydev"}
        assert _pylock_selected(pylock, dependency_groups=["default", "dev"]) == {
            "core",
            "mydev",
        }

    def test_package_reached_by_base_and_group_installs_for_either(
        self, tmp_path: Path
    ) -> None:
        """A group that re-requires a project dependency still gets it.

        The package answers to both names, so selecting the group alone
        installs it even though the project's own dependencies are out.
        """
        root = self._ROOT.replace('dev = ["mydev"]', 'dev = ["mydev", "core"]')
        pylock = self._lock(
            tmp_path,
            groups=("dev",),
            root=root,
            inputs=ResolveInputs(base_group="default"),
        )

        assert _pylock_markers(pylock)["core"] == (
            '"default" in dependency_groups or "dev" in dependency_groups'
        )
        assert _pylock_selected(pylock, dependency_groups=["dev"]) == {"core", "mydev"}

    def test_package_reached_by_base_and_extra_is_unconditional(
        self, tmp_path: Path
    ) -> None:
        """An extra re-requiring a project dependency leaves it unconditional."""
        root = self._ROOT.replace('cli = ["mytool"]', 'cli = ["mytool", "core"]')
        pylock = self._lock(tmp_path, extras=("cli",), root=root)

        assert _pylock_selected(pylock) == {"core"}

    def test_default_group_still_installs_by_default(self, tmp_path: Path) -> None:
        """A ``default-groups`` member carries the group marker and installs by default.

        PEP 751 seeds ``dependency_groups`` from ``default-groups`` when
        the installer is given no group selection, so the membership
        marker holds; an installer that explicitly selects no group
        (``dependency_groups=[]``) drops it.
        """
        pylock = self._lock(tmp_path, inputs=ResolveInputs(default_groups=("dev",)))

        assert pylock.default_groups == ("dev",)
        assert _pylock_selected(pylock) == {"core", "mydev"}
        assert _pylock_selected(pylock, dependency_groups=[]) == {"core"}

    def test_declared_default_groups_replace_rather_than_extend(
        self, tmp_path: Path
    ) -> None:
        """Declaring ``default-groups`` drops the base group from them.

        The project chose that selection, so nab does not add to it; the
        name goes back in by being declared there.
        """
        replaced = self._lock(
            tmp_path,
            inputs=ResolveInputs(base_group="base", default_groups=("dev",)),
        )

        assert replaced.default_groups == ("dev",)
        assert _pylock_selected(replaced) == {"mydev"}

    def test_naming_the_base_group_in_default_groups_keeps_it(
        self, tmp_path: Path
    ) -> None:
        """It is not a declared group, but ``default-groups`` accepts it."""
        pylock = self._lock(
            tmp_path,
            inputs=ResolveInputs(base_group="base", default_groups=("dev", "base")),
        )

        assert pylock.default_groups == ("base", "dev")
        assert _pylock_selected(pylock) == {"core", "mydev"}

    def test_selecting_the_base_group_by_name_refuses(self, tmp_path: Path) -> None:
        """It is project policy, not a per-run selection.

        ``default-groups`` takes the name; ``--groups`` does not, and
        being silently accepted there would make the flag a no-op.
        """
        with pytest.raises(LookupError, match="'default' not found"):
            self._lock(
                tmp_path,
                groups=("default",),
                inputs=ResolveInputs(base_group="default"),
            )

    def test_a_name_merely_resembling_it_is_allowed(self, tmp_path: Path) -> None:
        """``de_fault`` normalises to ``de-fault``, which collides with nothing."""
        root = self._ROOT.replace(
            '[dependency-groups]\ndev = ["mydev"]',
            '[dependency-groups]\nde_fault = ["mydev"]',
        )
        pylock = self._lock(
            tmp_path,
            groups=("de_fault",),
            root=root,
            inputs=ResolveInputs(base_group="default"),
        )

        assert pylock.dependency_groups == ("de-fault", "default")
        assert _pylock_selected(pylock, dependency_groups=["de-fault"]) == {"mydev"}

    def test_no_group_offered_names_nothing(self, tmp_path: Path) -> None:
        """With no group to select, nothing needs a name for the project's own."""
        root = self._ROOT.replace(
            '[dependency-groups]\ndev = ["mydev"]',
            '[dependency-groups]\ndefault = ["mydev"]',
        )
        pylock = self._lock(tmp_path, root=root)

        assert pylock.default_groups is None
        assert _pylock_markers(pylock) == {"core": None}

    def test_naming_them_gates_them_with_nothing_selected(self, tmp_path: Path) -> None:
        """The name means one thing whether or not the run selects a group.

        A lock written with no selection still conditions the project's own
        dependencies, so an installer reading two locks of the same
        project does not get two answers to the same request.
        """
        pylock = self._lock(
            tmp_path,
            inputs=ResolveInputs(base_group="default"),
        )

        assert _pylock_markers(pylock) == {"core": '"default" in dependency_groups'}
        assert _pylock_selected(pylock) == {"core"}
        assert _pylock_selected(pylock, dependency_groups=[]) == set()

    def test_dynamic_project_dependencies_still_refuse(self, tmp_path: Path) -> None:
        """Setting the option does not open a path around the refusal.

        There is nothing to name when the project's own dependencies need
        a build to compute, and this run stops before that matters.
        """
        root = self._ROOT.replace(
            'dependencies = ["core"]', 'dynamic = ["dependencies"]'
        )

        with pytest.raises(InvalidProjectRequirementError, match="declared dynamic"):
            self._lock(
                tmp_path,
                groups=("dev",),
                root=root,
                inputs=ResolveInputs(base_group="default"),
            )

    def test_no_selection_leaves_every_package_unmarked(self, tmp_path: Path) -> None:
        pylock = self._lock(tmp_path)

        assert [pkg.marker for pkg in pylock.packages] == [None]
        assert _pylock_selected(pylock) == {"core"}

    def test_marker_excluded_extra_requirement_is_not_locked(
        self, tmp_path: Path
    ) -> None:
        """A requirement the target Python excludes is in no install context."""
        root = self._ROOT.replace(
            'cli = ["mytool"]',
            'cli = ["mytool", "mydev ; python_version < \'3.9\'"]',
        )
        pylock = self._lock(tmp_path, extras=("cli",), root=root)

        assert set(_pylock_markers(pylock)) == {"core", "mytool", "subtool"}

    def test_extra_requiring_an_extra_of_a_base_package(self, tmp_path: Path) -> None:
        """``cli = ["core[fancy]"]`` leaves core unconditional and marks fancy's dep."""
        root = self._ROOT.replace('cli = ["mytool"]', 'cli = ["core[fancy]"]')
        pylock = self._lock(
            tmp_path,
            extras=("cli",),
            root=root,
            members={
                "core": '[project]\nname = "core"\nversion = "1.0"\n'
                '[project.optional-dependencies]\nfancy = ["subtool"]\n',
                "subtool": TestExtraAndGroupMembershipMarkers._MEMBERS["subtool"],
                "mytool": TestExtraAndGroupMembershipMarkers._MEMBERS["mytool"],
                "mydev": TestExtraAndGroupMembershipMarkers._MEMBERS["mydev"],
            },
        )

        assert _pylock_markers(pylock) == {"core": None, "subtool": '"cli" in extras'}

    def test_matrix_gates_the_extra_on_every_target(self, tmp_path: Path) -> None:
        """A matrix attaches the extra selection to every target.

        The selection condition belongs to the install context. An extra that
        every target reaches the same way carries
        the bare membership clause.
        """
        pylock = self._lock(
            tmp_path,
            extras=("cli",),
            inputs=ResolveInputs(build_policy=BuildPolicy.NEVER),
            targets=Matrix(
                python=">=3.11,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        assert _pylock_markers(pylock) == {
            "core": None,
            "mytool": '"cli" in extras',
            "subtool": '"cli" in extras',
        }


class TestConflictMemberMembershipMarkers:
    """The lock records which conflicting extras reach each package.

    End to end from ``pyproject.toml`` to the emitted lock, for
    ``nab lock --extra cpu --extra gpu --extra docs`` over an
    ``at-most-one`` cpu/gpu set.  ``shared-lib`` is a direct requirement
    of both ``cpu`` and ``docs``, so its ``packages.marker`` has to name
    both selections.
    """

    _NAMES: ClassVar[tuple[str, ...]] = (
        "core",
        "shared-lib",
        "cpu-only",
        "gpu-only",
        "sphinx",
    )

    _MEMBERS: ClassVar[dict[str, str]] = {
        name: f'[project]\nname = "{name}"\nversion = "1.0"\n' for name in _NAMES
    }

    _ROOT: ClassVar[str] = (
        '[project]\nname = "app"\nversion = "1.0"\ndependencies = ["core"]\n'
        "[project.optional-dependencies]\n"
        'cpu = ["shared-lib", "cpu-only"]\n'
        'gpu = ["gpu-only"]\n'
        'docs = ["shared-lib", "sphinx"]\n'
    )

    def _lock(self, tmp_path: Path) -> Pylock:
        return TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            extras=("cpu", "gpu", "docs"),
            root=self._ROOT,
            members=self._MEMBERS,
            inputs=ResolveInputs(conflicts=(_extras_conflict("cpu", "gpu"),)),
        )

    def test_shared_package_names_both_selections_that_reach_it(
        self, tmp_path: Path
    ) -> None:
        markers = _pylock_markers(self._lock(tmp_path))

        assert markers["shared-lib"] == '"cpu" in extras or "docs" in extras'
        assert markers["sphinx"] == '"docs" in extras'
        assert markers["core"] is None

    def test_selecting_the_member_alone_installs_what_it_requires(
        self, tmp_path: Path
    ) -> None:
        """``shared-lib`` is a direct requirement of the ``cpu`` extra."""
        pylock = self._lock(tmp_path)

        assert _pylock_selected(pylock, extras=["cpu"]) == {
            "core",
            "cpu-only",
            "shared-lib",
        }
        assert _pylock_selected(pylock, extras=["gpu"]) == {"core", "gpu-only"}
        assert _pylock_selected(pylock, extras=["docs"]) == {
            "core",
            "shared-lib",
            "sphinx",
        }
        assert _pylock_selected(pylock) == {"core"}


class TestSidecarFetchFailure:
    """An advertised sidecar the index fails to serve fails the resolve."""

    def test_persistent_503_on_a_sidecar_does_not_pin_an_older_version(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        """A 503 that outlives the retries must not read as "no sidecar here".

        pkg 2.0 is wheel-only, so a sidecar recorded absent leaves the version
        with no metadata source: the resolver would drop 2.0 and quietly pin 1.0.
        """
        respx_mock.get("https://pypi.org/simple/pkg/").mock(
            return_value=_wheel_listing("pkg", "1.0", "2.0")
        )
        _serve_metadata(respx_mock, "pkg", "1.0")
        respx_mock.get(
            "https://files.example.com/pkg-2.0-py3-none-any.whl.metadata"
        ).respond(503)

        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["pkg"]\n'
        )

        with pytest.raises(HttpError, match="503"):
            _resolved(pyproject, HttpxAsyncTransport(), python_version="3.12.0")


class TestIndexCacheFloorOnAWarmResolve:
    """``[tool.nab.index.<name>] assume-fresh-seconds`` reaches the resolve.

    The index stamps ``max-age=0``, so its listing is stale the moment it is
    cached and a second resolve would revalidate it. The floor serves the
    cached copy instead, hiding a release published inside the window. A
    separate cache for the same project without the floor is the control.
    """

    _INDEX = "https://internal.example/simple/"

    @classmethod
    def _resolve_pins(
        cls, pyproject: Path, cache_dir: Path, *, floor: bool
    ) -> dict[str, Version]:
        """Resolve through the cache with the requested minimum freshness."""
        overrides = (
            {"internal": IndexOverride(assume_fresh_seconds=3600)} if floor else {}
        )

        result = _resolved(
            pyproject,
            HttpxAsyncTransport(),
            cache_dir=cache_dir,
            python_version="3.12.0",
            inputs=ResolveInputs(
                indexes=(IndexConfig("internal", cls._INDEX),),
                index_overrides=overrides,
            ),
        )
        return _pins(result)

    def test_floor_hides_a_release_published_inside_the_window(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        """Only the index with a freshness floor reuses the stale listing."""
        listing = respx_mock.get(f"{self._INDEX}foo/").mock(
            return_value=_wheel_listing("foo", "1.0", stale=True)
        )
        for version in ("1.0", "2.0"):
            _serve_metadata(respx_mock, "foo", version)

        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\nname = "app"\nversion = "0"\ndependencies = ["foo"]\n'
        )
        floored_cache = tmp_path / "cache-floored"
        plain_cache = tmp_path / "cache-plain"

        # Warm both caches on the 1.0 listing.
        assert self._resolve_pins(project, floored_cache, floor=True) == {
            "foo": Version("1.0")
        }
        assert self._resolve_pins(project, plain_cache, floor=False) == {
            "foo": Version("1.0")
        }
        warm_requests = listing.call_count

        # foo 2.0 is published, inside the floored index's window.
        listing.mock(return_value=_wheel_listing("foo", "1.0", "2.0", stale=True))

        assert self._resolve_pins(project, floored_cache, floor=True) == {
            "foo": Version("1.0")
        }
        assert listing.call_count == warm_requests

        assert self._resolve_pins(project, plain_cache, floor=False) == {
            "foo": Version("2.0")
        }
        assert listing.call_count == warm_requests + 1


class _RecordingSink:
    """A :class:`~nab_project.resolve.ProgressSink` that records its calls."""

    def __init__(self) -> None:
        self.fetches = 0
        self.pins: list[int] = []

    def on_fetch(self) -> None:
        self.fetches += 1

    def on_pin(self, decided: int) -> None:
        self.pins.append(decided)


class TestProgressReporting:
    """The progress sink is threaded to the coordinator and the resolver."""

    def test_batch_reuses_fetches_for_distinct_resolutions(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        _serve_wheel(respx_mock, "foo", requires="Requires-Dist: shared\n")
        _serve_wheel(respx_mock, "bar", requires="Requires-Dist: shared\n")
        listing, metadata = _serve_wheel(respx_mock, "shared")
        path = tmp_path / "pyproject.toml"
        path.write_text(
            '[project]\nname="app"\n[dependency-groups]\none=["foo"]\ntwo=["bar"]\n'
        )

        with ResolveBatch(HttpxAsyncTransport) as batch:
            one = _resolved(path, batch, groups=("one",))
            two = _resolved(
                path,
                batch,
                groups=("two",),
                inputs=ResolveInputs(constraints=("shared<2",)),
            )

        assert set(_pins(one)) == {"foo", "shared"}
        assert set(_pins(two)) == {"bar", "shared"}
        assert listing.call_count == 1
        assert metadata.call_count == 1

    def test_later_batch_target_retains_its_wheel(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        filenames = [
            "foo-1-py3-none-manylinux_2_17_x86_64.whl",
            "foo-2-py3-none-win_amd64.whl",
        ]
        files = []
        for version, name in enumerate(filenames, 1):
            url = f"https://files.example.com/{name}"
            files.append({"filename": name, "url": url, "core-metadata": True})
            respx_mock.get(url + ".metadata").respond(
                text=f"Metadata-Version: 2.1\nName: foo\nVersion: {version}\n"
            )
        listing = respx_mock.get("https://pypi.org/simple/foo/").respond(
            json={"meta": {"api-version": "1.0"}, "name": "foo", "files": files}
        )
        path = tmp_path / "pyproject.toml"
        path.write_text('[project]\ndependencies=["foo"]\n')

        with ResolveBatch(HttpxAsyncTransport) as batch:
            for platform, expected in (("linux_x86_64", "1"), ("windows_amd64", "2")):
                target = ResolveTarget.for_declared(
                    python_version="3.12", spec=PlatformSpec(platform)
                )
                result = _resolved(path, batch, targets=[target])
                assert _pins(result) == {"foo": Version(expected)}

        assert listing.call_count == 1

    def test_batch_keeps_indexes_separate(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        _serve_wheel(respx_mock, "foo")
        private = "https://private.example/simple/"
        respx_mock.get(private + "foo/").respond(404)
        project = tmp_path / "pyproject.toml"
        project.write_text('[project]\ndependencies=["foo"]\n')
        target = ResolveTarget.for_host()

        with ResolveBatch(HttpxAsyncTransport) as batch:
            public = resolve_for_targets(project, batch, targets=[target])
            missing = resolve_for_targets(
                project,
                batch,
                targets=[target],
                inputs=ResolveInputs(indexes=(IndexConfig("private", private),)),
            )

        assert _pins(public) == {"foo": Version("1.0")}
        assert not missing.success

    def test_sink_counts_one_fetch_per_listing_and_records_pins(
        self, tmp_path: Path, respx_mock: respx.MockRouter
    ) -> None:
        """A real coordinator fires ``on_fetch`` once per listing it reads."""
        _serve_wheel(respx_mock, "foo", requires="Requires-Dist: bar\n")
        _serve_wheel(respx_mock, "bar")

        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n',
            encoding="utf-8",
        )

        sink = _RecordingSink()

        result = _resolved(
            pyproject, HttpxAsyncTransport(), python_version="3.12.0", progress=sink
        )

        assert _pins(result) == {"foo": Version("1.0"), "bar": Version("1.0")}
        assert sink.fetches == 2

        # The root project is decided as well, so the pin gauge reads three.
        assert sink.pins[-1] == 3

    def test_observer_reports_decision_and_backjump_levels(self) -> None:
        sink = _RecordingSink()
        observer = _ResolveObserver(sink)
        observer.on_decision("foo", Version("1.0"), 3)
        observer.on_backjump(3, 1)
        assert sink.pins == [3, 1]

    def test_observer_without_sink_only_logs(self) -> None:
        observer = _ResolveObserver(None)
        observer.on_decision("foo", Version("1.0"), 3)
        observer.on_backjump(3, 1)


class TestResolveTransportCleanup:
    """Setup refusals release the transport before coordinator ownership."""

    @pytest.mark.parametrize(
        "failure", ["build-selection", "duplicate-indexes", "batch-duplicate-indexes"]
    )
    def test_setup_failure_closes_client_inside_running_loop(
        self, tmp_path: Path, failure: str
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "root"\ndependencies = []\n')
        build_requirements = failure == "build-selection"
        inputs = (
            ResolveInputs()
            if build_requirements
            else ResolveInputs(
                indexes=(
                    IndexConfig("same", "https://one.invalid/simple/"),
                    IndexConfig("same", "https://two.invalid/simple/"),
                )
            )
        )
        expected = (
            "a build-requirements resolve has no groups or extras"
            if build_requirements
            else "duplicate index names"
        )

        transport = HttpxAsyncTransport(http2=False)
        original_close = transport.aclose
        close_loops: list[asyncio.AbstractEventLoop] = []

        async def close_client() -> None:
            await original_close()
            close_loops.append(asyncio.get_running_loop())

        async def attempt() -> None:
            host_loop = asyncio.get_running_loop()
            with (
                ResolveBatch(lambda: transport) as batch,
                pytest.raises(ValueError, match=expected),
            ):
                resolve_for_targets(
                    pyproject,
                    batch if failure == "batch-duplicate-indexes" else transport,
                    targets=(ResolveTarget.for_host(),),
                    inputs=inputs,
                    groups=("dev",) if build_requirements else (),
                    build_requirements=build_requirements,
                )

            assert len(close_loops) == 1
            assert close_loops[0] is not host_loop
            assert close_loops[0].is_closed()

        try:
            with (
                patch.object(transport, "get") as get,
                patch.object(transport, "aclose", side_effect=close_client) as close,
            ):
                asyncio.run(attempt())
                get.assert_not_awaited()
                close.assert_awaited_once_with()
        finally:
            asyncio.run(original_close())


class TestBuildRequirementsResolve:
    """``build_requirements`` swaps the roots for ``[build-system].requires``."""

    @pytest.mark.parametrize(
        ("build", "expected"), [(True, "hatchling"), (False, "runtime-only")]
    )
    def test_build_and_runtime_requirements_select_separate_roots(
        self, tmp_path: Path, *, build: bool, expected: str
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text(
            '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
            '[build-system]\nrequires = ["hatchling"]\n'
        )
        coordinator = make_coordinator(
            listings={
                name: _index_wheels(name, "2.0")
                for name in ("runtime-only", "hatchling")
            },
            auto_metadata=True,
        )

        with _use_fetch_port(coordinator):
            result = _resolved(
                project, python_version="3.12.0", build_requirements=build
            )

        assert _pins(result) == {expected: Version("2.0")}

    def test_default_groups_do_not_reach_a_build_lock(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = []\n'
            '[build-system]\nrequires = ["hatchling"]\n'
            "[dependency-groups]\n"
            'dev = ["pytest"]\n',
            encoding="utf-8",
        )
        inputs = ResolveInputs(default_groups=("dev",))
        targets = (ResolveTarget.for_host(),)

        runtime = plan_project_inputs(pyproject, inputs, targets)
        build = plan_project_inputs(pyproject, inputs, targets, build_requirements=True)

        (runtime_fork,) = runtime.forks
        (build_fork,) = build.forks
        assert runtime_fork.requirements == (Requirement("pytest"),)
        assert build_fork.requirements == (Requirement("hatchling"),)
        assert build.inputs.default_groups == ()

    def test_a_build_lock_ignores_runtime_conflict_policy(self, tmp_path: Path) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = []\n'
            '[build-system]\nrequires = ["hatchling"]\n'
            "[dependency-groups]\n"
            'cpu = ["torch-cpu"]\n'
            'gpu = ["torch-gpu"]\n',
            encoding="utf-8",
        )
        inputs = ResolveInputs(
            conflicts=(
                _groups_conflict("cpu", "gpu", policy=ConflictPolicy.EXACTLY_ONE),
            )
        )
        targets = (ResolveTarget.for_host(),)

        with pytest.raises(ConflictSelectionError, match="exactly one"):
            plan_project_inputs(pyproject, inputs, targets)

        build = plan_project_inputs(pyproject, inputs, targets, build_requirements=True)

        (fork,) = build.forks
        assert fork.requirements == (Requirement("hatchling"),)
        assert build.inputs.conflicts == ()

    def test_every_target_gets_the_build_requires(
        self, planned_resolves: list[_EngineCall], tmp_path: Path
    ) -> None:
        """A static requires list needs no interpreter to read, so it goes wide."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
            '[build-system]\nrequires = ["hatchling"]\n'
        )

        resolve_for_targets(
            pyproject,
            _NoIndexTransport(),
            targets=(
                ResolveTarget.for_declared(
                    python_version="3.11", spec=PlatformSpec("linux_x86_64")
                ),
                ResolveTarget.for_declared(
                    python_version="3.12", spec=PlatformSpec("linux_x86_64")
                ),
            ),
            build_requirements=True,
        )

        (call,) = planned_resolves
        assert [t.label for t in call.result.targets] == [
            "py311-linux_x86_64",
            "py312-linux_x86_64",
        ]

        (fork,) = call.forks
        assert [str(r) for r in fork.requirements] == ["hatchling"]

    def test_no_build_system_is_an_error(self, tmp_path: Path) -> None:
        """The PEP 517 default backend is a fallback, not a thing to pin."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "proj"\ndependencies = ["foo"]\n')

        with pytest.raises(
            InvalidProjectRequirementError, match=r"declares no \[build-system\]"
        ):
            _resolved(pyproject, build_requirements=True)

    @pytest.mark.parametrize(("groups", "extras"), [(("dev",), ()), ((), ("gpu",))])
    def test_a_selection_is_refused(
        self, tmp_path: Path, groups: tuple[str, ...], extras: tuple[str, ...]
    ) -> None:
        project = tmp_path / "pyproject.toml"
        project.write_text('[build-system]\nrequires = ["hatchling"]\n')

        with pytest.raises(ValueError, match="no groups or extras"):
            _resolved(project, build_requirements=True, groups=groups, extras=extras)


class TestBuildRequirementsConfig:
    def test_drops_every_selection_setting(self) -> None:
        """Nothing describing a group or extra survives into a build lock."""
        inputs = ResolveInputs(
            default_groups=("dev",),
            base_group="default",
            conflicts=(
                ConflictSet(
                    members=(
                        ConflictMember(kind=ConflictKind.GROUP, name="cpu"),
                        ConflictMember(kind=ConflictKind.GROUP, name="gpu"),
                    )
                ),
            ),
        )

        pruned = inputs_for_build_requirements(inputs)

        assert pruned.default_groups == ()
        assert pruned.base_group is None
        assert pruned.conflicts == ()

    def test_keeps_the_settings_a_resolve_still_needs(self) -> None:
        """Constraints and the resolve window are not part of the selection."""
        inputs = ResolveInputs(constraints=("urllib3<2",), requires_python=">=3.10")

        pruned = inputs_for_build_requirements(inputs)

        assert pruned.constraints == ("urllib3<2",)
        assert pruned.requires_python == ">=3.10"


class TestBuildGroup:
    """``[tool.nab].build-group`` carries the build requirements in the lock."""

    _PYPROJECT = (
        '[project]\nname = "proj"\ndependencies = ["runtime-only"]\n'
        '[build-system]\nrequires = ["hatchling"]\n'
    )

    @staticmethod
    def _resolve(
        pyproject: Path,
        *,
        inputs: ResolveInputs | None = None,
        groups: Sequence[str] = (),
        targets: Sequence[ResolveTarget] | None = None,
        build_requirements: bool = False,
    ) -> ResolveResult:
        index = pyproject.parent / "wheels"
        index.mkdir()
        for package in ("runtime-only", "hatchling", "torch-cpu", "torch-gpu"):
            filename = f"{package.replace('-', '_')}-2.0-py3-none-any.whl"
            make_installable_wheel(index / filename, package, "2.0")

        config = ResolveInputs() if inputs is None else inputs
        config = config.replace(indexes=(IndexConfig("wheels", index.as_uri()),))

        return _resolved(
            pyproject,
            HttpxAsyncTransport(),
            targets=targets,
            inputs=config,
            groups=groups,
            offline=True,
            build_requirements=build_requirements,
        )

    def test_build_requires_join_the_resolve(self, tmp_path: Path) -> None:
        """Naming a group puts the build requirements in the lock."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._PYPROJECT)

        result = self._resolve(
            pyproject, inputs=ResolveInputs(base_group="main", build_group="build")
        )

        assert _pins(result) == {
            "runtime-only": Version("2.0"),
            "hatchling": Version("2.0"),
        }

    def test_unset_leaves_them_out(self, tmp_path: Path) -> None:
        """A lock says nothing about how the project is built by default."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._PYPROJECT)

        result = self._resolve(pyproject)

        assert _pins(result) == {"runtime-only": Version("2.0")}

    def test_no_build_system_is_an_error(self, tmp_path: Path) -> None:
        """Naming a group for requirements the project does not declare."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "proj"\ndependencies = []\n')

        with pytest.raises(
            InvalidProjectRequirementError, match=r"declares no \[build-system\]"
        ):
            self._resolve(
                pyproject,
                inputs=ResolveInputs(base_group="main", build_group="build"),
            )

    @pytest.mark.parametrize("defaults", [(), ("build",)])
    def test_a_build_requirements_lock_drops_the_group(
        self, tmp_path: Path, defaults: tuple[str, ...]
    ) -> None:
        """Its build-requirement roots remain unconditional.

        The pins are the same either way, so what the group would change is
        the lock offering an unused selection name.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._PYPROJECT)
        configured = ResolveInputs(
            base_group="main", build_group="build", default_groups=defaults
        )
        inputs = inputs_for_build_requirements(configured)

        result = self._resolve(pyproject, inputs=configured, build_requirements=True)
        lock_input = build_lock_input(result, inputs=inputs)

        assert _pins(result) == {"hatchling": Version("2.0")}
        assert lock_input.build_group is None
        assert lock_input.active_groups == ()
        assert lock_input.default_groups == ()

    def test_build_requires_join_every_conflict_fork(self, tmp_path: Path) -> None:
        """Both conflict forks include the same build requirements."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            self._PYPROJECT + "[dependency-groups]\n"
            'cpu = ["torch-cpu"]\n'
            'gpu = ["torch-gpu"]\n'
        )

        groups = ("cpu", "gpu")
        inputs = ResolveInputs(
            base_group="main",
            build_group="build",
            conflicts=(_groups_conflict(*groups),),
        )

        result = self._resolve(pyproject, groups=groups, inputs=inputs)
        lock_input = build_lock_input(result, inputs=inputs, dependency_groups=groups)
        lock = build_pylock(lock_input, lock_dir=tmp_path)

        assert _pylock_selected(lock, dependency_groups=["build"]) == {"hatchling"}
        assert _pylock_selected(lock, dependency_groups=["cpu", "build"]) == {
            "hatchling",
            "torch-cpu",
        }
        assert _pylock_selected(lock, dependency_groups=["gpu", "build"]) == {
            "hatchling",
            "torch-gpu",
        }

    def test_the_matrix_still_expands(self, tmp_path: Path) -> None:
        """A static requires list needs no interpreter to read, so it goes wide."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._PYPROJECT)

        result = self._resolve(
            pyproject,
            inputs=ResolveInputs(
                base_group="main",
                build_group="build",
                build_policy=BuildPolicy.NEVER,
            ),
            targets=Matrix(
                python=">=3.11,<3.13", platforms=(PlatformSpec("linux_x86_64"),)
            ).expand(),
        )

        pins = {"runtime-only": Version("2.0"), "hatchling": Version("2.0")}

        assert {
            target.target.label: target.pins for target in result.target_results
        } == {
            "py311-linux_x86_64": pins,
            "py312-linux_x86_64": pins,
        }


class TestBuildGroupMarkers:
    """``build-group`` marks ``[build-system].requires`` end to end."""

    _MEMBERS: ClassVar[dict[str, str]] = {
        "core": '[project]\nname = "core"\nversion = "1.0"\n',
        "mydev": '[project]\nname = "mydev"\nversion = "3.0"\n',
        "builder": '[project]\nname = "builder"\nversion = "5.0"\n',
    }

    _ROOT = (
        '[project]\nname = "app"\nversion = "1.0"\ndependencies = ["core"]\n'
        '[dependency-groups]\ndev = ["mydev"]\n'
        '[build-system]\nrequires = ["builder"]\n'
    )

    def _lock(
        self,
        tmp_path: Path,
        *,
        groups: tuple[str, ...] = (),
        default_groups: tuple[str, ...] = (),
    ) -> Pylock:
        """Lock the runtime and build requirements under their own groups."""
        return TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            groups=groups,
            root=self._ROOT,
            members=self._MEMBERS,
            inputs=ResolveInputs(
                base_group="main", build_group="build", default_groups=default_groups
            ),
        )

    @pytest.mark.parametrize(
        ("defaults", "selected"),
        [
            (("build",), {"builder"}),
            (("main", "build"), {"core", "builder"}),
            (("dev", "build"), {"mydev", "builder"}),
            (("dev", "main", "build"), {"mydev", "core", "builder"}),
            (("BUILD", "Main", "build"), {"core", "builder"}),
        ],
    )
    def test_build_group_can_install_by_default(
        self, tmp_path: Path, defaults: tuple[str, ...], selected: set[str]
    ) -> None:
        pylock = self._lock(tmp_path, default_groups=defaults)

        assert pylock.default_groups == tuple(sorted({n.lower() for n in defaults}))
        assert _pylock_selected(pylock) == selected
        assert _pylock_selected(pylock, dependency_groups=[]) == set()

        assert _pylock_selected(pylock, dependency_groups=["main"]) == {"core"}
        assert _pylock_selected(pylock, dependency_groups=["build"]) == {"builder"}

    def test_build_default_retains_shared_transitive_dependencies(
        self, tmp_path: Path
    ) -> None:
        members = self._MEMBERS | {
            "builder": self._MEMBERS["builder"] + 'dependencies = ["core"]\n'
        }
        pylock = TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            root=self._ROOT,
            members=members,
            inputs=ResolveInputs(
                base_group="main", build_group="build", default_groups=("build",)
            ),
        )

        assert _pylock_selected(pylock) == {"builder", "core"}
        assert _pylock_selected(pylock, dependency_groups=["main"]) == {"core"}
        assert _pylock_markers(pylock)["core"] == (
            '"build" in dependency_groups or "main" in dependency_groups'
        )

    def test_build_default_normalizes_group_separators(self, tmp_path: Path) -> None:
        pylock = TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            root=self._ROOT,
            members=self._MEMBERS,
            inputs=ResolveInputs(
                base_group="main",
                build_group="build-system",
                default_groups=("BUILD_System", "build.system"),
            ),
        )

        assert pylock.default_groups == ("build-system",)
        assert _pylock_selected(pylock) == {"builder"}

    def test_empty_build_requirements_allow_a_default(self, tmp_path: Path) -> None:
        pylock = TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            root=self._ROOT.replace('requires = ["builder"]', "requires = []"),
            members=self._MEMBERS,
            inputs=ResolveInputs(
                base_group="main", build_group="build", default_groups=("build",)
            ),
        )

        assert pylock.default_groups == ("build",)
        assert _pylock_selected(pylock) == set()

    def test_build_default_selects_its_conflict_fork(self, tmp_path: Path) -> None:
        pylock = TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            root=self._ROOT,
            members=self._MEMBERS,
            groups=("dev",),
            inputs=ResolveInputs(
                base_group="main",
                build_group="build",
                default_groups=("build",),
                conflicts=(_groups_conflict("build", "dev"),),
            ),
        )

        assert _pylock_selected(pylock) == {"builder"}
        assert _pylock_selected(pylock, dependency_groups=["dev"]) == {"mydev"}

    @pytest.mark.parametrize("group", ["build", "ghost"])
    def test_default_build_group_does_not_accept_undeclared_cli_groups(
        self, tmp_path: Path, group: str
    ) -> None:
        with pytest.raises(LookupError, match=f"'{group}' not found"):
            self._lock(
                tmp_path,
                groups=(group,),
                default_groups=("build",),
            )

    def test_default_build_group_still_rejects_unknown_defaults(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(LookupError, match="'ghost' not found"):
            self._lock(tmp_path, default_groups=("build", "ghost"))

    def test_each_side_gates_on_its_own_name(self, tmp_path: Path) -> None:
        """Only the build group reaches the build requirement."""
        pylock = self._lock(tmp_path)

        assert _pylock_markers(pylock) == {
            "core": '"main" in dependency_groups',
            "builder": '"build" in dependency_groups',
        }

    def test_the_build_name_is_selectable_but_not_a_default(
        self, tmp_path: Path
    ) -> None:
        """An install that asks for no group is installing, not building."""
        pylock = self._lock(tmp_path)

        assert pylock.dependency_groups == ("build", "main")
        assert pylock.default_groups == ("main",)

        assert _pylock_selected(pylock) == {"core"}

    def test_the_build_requirements_can_be_asked_for_alone(
        self, tmp_path: Path
    ) -> None:
        """Naming the rest is what makes the build side selectable on its own."""
        pylock = self._lock(tmp_path)

        assert _pylock_selected(pylock, dependency_groups=["build"]) == {"builder"}
        assert _pylock_selected(pylock, dependency_groups=["main"]) == {"core"}
        assert _pylock_selected(pylock, dependency_groups=["main", "build"]) == {
            "core",
            "builder",
        }

    def test_a_selected_group_keeps_its_own_gate(self, tmp_path: Path) -> None:
        """The build group is one selector among the run's own selection."""
        pylock = self._lock(tmp_path, groups=("dev",))

        assert _pylock_markers(pylock)["mydev"] == '"dev" in dependency_groups'
        assert _pylock_selected(pylock, dependency_groups=["dev"]) == {"mydev"}


class TestConfiguredGroupConflicts:
    """A conflict may name ``base-group`` or ``build-group``, which forks."""

    _ROOT = (
        '[project]\nname = "proj"\nversion = "1.0"\n'
        'dependencies = ["packaging<24", "requests"]\n'
        '[build-system]\nrequires = ["setuptools>=70", "packaging>=24"]\n'
        "[dependency-groups]\n"
        'dev = ["pytest"]\n'
    )

    _INPUTS: ClassVar[ResolveInputs] = ResolveInputs(
        base_group="main", build_group="build"
    )

    @staticmethod
    def _planned(
        pyproject: Path,
        *,
        inputs: ResolveInputs = _INPUTS,
        groups: tuple[str, ...] = (),
    ) -> ProjectPlan:
        return plan_project_inputs(
            pyproject,
            inputs,
            (ResolveTarget.for_host_python("3.12.0"),),
            groups=groups,
        )

    def _forks(
        self,
        tmp_path: Path,
        *,
        conflicts: tuple[ConflictSet, ...] = (),
        groups: tuple[str, ...] = (),
    ) -> list[ResolveFork]:
        """The forks the root project plans under ``conflicts``."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._ROOT)

        return self._planned(
            pyproject, inputs=self._INPUTS.replace(conflicts=conflicts), groups=groups
        ).forks

    def test_the_two_sides_resolve_separately(self, tmp_path: Path) -> None:
        """Each fork carries one context, so neither constrains the other."""
        forks = self._forks(tmp_path, conflicts=(_groups_conflict("main", "build"),))

        assert [f.selection for f in forks] == [
            (("group", "main"),),
            (("group", "build"),),
        ]
        assert [str(r) for r in forks[0].requirements] == ["packaging<24", "requests"]
        assert [str(r) for r in forks[1].requirements] == [
            "setuptools>=70",
            "packaging>=24",
        ]

    def test_each_fork_claims_only_the_context_it_walked(self, tmp_path: Path) -> None:
        """A fork that skipped build requirements has no selection for them."""
        main_fork, build_fork = self._forks(
            tmp_path, conflicts=(_groups_conflict("main", "build"),)
        )

        assert main_fork.contexts is not None
        assert build_fork.contexts is not None
        assert [str(r) for r in main_fork.contexts.project] == [
            "packaging<24",
            "requests",
        ]
        assert ("group", "build") not in main_fork.contexts.selectors

        assert build_fork.contexts.project == ()
        assert ("group", "build") in build_fork.contexts.selectors

    def test_the_base_pass_carries_neither_side(self, tmp_path: Path) -> None:
        """With both contexts conflicted, no dependency is a base dependency.

        That is what lets the two forks pin one package differently: a
        divergence is only refused for a package the base pass named.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._ROOT)

        plan = self._planned(
            pyproject,
            inputs=self._INPUTS.replace(conflicts=(_groups_conflict("main", "build"),)),
        )

        assert plan.base_requirements == []

    def test_without_the_conflict_both_sides_share_one_resolve(
        self, tmp_path: Path
    ) -> None:
        """The default is co-resolution, which is what one version space means."""
        (fork,) = self._forks(tmp_path)

        assert fork.selection == ()
        assert [str(r) for r in fork.requirements] == [
            "packaging<24",
            "requests",
            "setuptools>=70",
            "packaging>=24",
        ]

    def test_a_build_group_may_conflict_with_a_declared_group(
        self, tmp_path: Path
    ) -> None:
        """The build group and a declared group can require different pins."""
        forks = self._forks(
            tmp_path,
            conflicts=(_groups_conflict("build", "dev"),),
            groups=("dev",),
        )

        assert [f.selection for f in forks] == [
            (("group", "build"),),
            (("group", "dev"),),
        ]
        build_fork, dev_fork = forks
        assert "setuptools>=70" in {str(r) for r in build_fork.requirements}
        assert "pytest" not in {str(r) for r in build_fork.requirements}
        assert "pytest" in {str(r) for r in dev_fork.requirements}
        assert "setuptools>=70" not in {str(r) for r in dev_fork.requirements}

    def test_the_project_dependencies_stay_in_every_fork_of_that_set(
        self, tmp_path: Path
    ) -> None:
        """Only conflicting base-group moves the project's own dependencies."""
        forks = self._forks(
            tmp_path,
            conflicts=(_groups_conflict("build", "dev"),),
            groups=("dev",),
        )

        for fork in forks:
            assert "packaging<24" in {str(r) for r in fork.requirements}

    def test_a_three_member_set_forks_three_ways(self, tmp_path: Path) -> None:
        """The documented form conflicts all three groups at once."""
        forks = self._forks(
            tmp_path,
            conflicts=(_groups_conflict("main", "build", "dev"),),
            groups=("dev",),
        )

        assert [f.selection for f in forks] == [
            (("group", "main"),),
            (("group", "build"),),
            (("group", "dev"),),
        ]
        assert forks[2].contexts is not None
        assert forks[2].contexts.project == ()

    def test_an_exactly_one_set_is_satisfied_by_a_configured_member(
        self, tmp_path: Path
    ) -> None:
        """A configured member counts towards the minimum without being selected."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._ROOT)

        forks = self._planned(
            pyproject,
            inputs=self._INPUTS.replace(
                conflicts=(
                    _groups_conflict(
                        "main", "build", policy=ConflictPolicy.EXACTLY_ONE
                    ),
                )
            ),
        ).forks

        assert [f.selection for f in forks] == [
            (("group", "main"),),
            (("group", "build"),),
        ]

    def test_an_umbrella_group_reaching_a_conflicted_member_is_refused(
        self, tmp_path: Path
    ) -> None:
        """A fork can only carry a member the run selected directly.

        The umbrella reaches ``dev`` without naming it, so this fork would
        carry the project's own dependencies and ``dev`` together, which
        the declaration says cannot happen.
        """
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\nversion = "1.0"\ndependencies = ["core"]\n'
            "[dependency-groups]\n"
            'dev = ["mydev"]\n'
            'all = [{ include-group = "dev" }]\n'
        )

        with pytest.raises(ConflictSelectionError, match="cannot be selected together"):
            self._planned(
                pyproject,
                groups=("all",),
                inputs=ResolveInputs(
                    base_group="main",
                    conflicts=(_groups_conflict("main", "dev"),),
                ),
            )

    def test_a_near_miss_for_a_configured_name_still_raises(
        self, tmp_path: Path
    ) -> None:
        """Widening the known names must not let an inert member through."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._ROOT)

        with pytest.raises(ConfigError, match="build-tools"):
            self._planned(
                pyproject,
                groups=("dev",),
                inputs=self._INPUTS.replace(
                    conflicts=(_groups_conflict("build-tools", "dev"),)
                ),
            )

    def test_an_unset_configured_name_is_not_known(self, tmp_path: Path) -> None:
        """``build`` names nothing when build-group is unset."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\nversion = "1.0"\ndependencies = []\n'
            "[dependency-groups]\n"
            'dev = ["pytest"]\n'
        )

        with pytest.raises(ConfigError, match="group 'build'"):
            self._planned(
                pyproject,
                groups=("dev",),
                inputs=ResolveInputs(conflicts=(_groups_conflict("build", "dev"),)),
            )


class TestConfiguredGroupConflictMarkers:
    """A declared main/build conflict emits one lock with two version spaces."""

    _MEMBERS: ClassVar[dict[str, str]] = {
        "core": '[project]\nname = "core"\nversion = "1.0"\n',
        "builder": '[project]\nname = "builder"\nversion = "5.0"\n',
    }

    _ROOT = (
        '[project]\nname = "app"\nversion = "1.0"\ndependencies = ["core"]\n'
        '[build-system]\nrequires = ["builder"]\n'
    )

    def _lock(self, tmp_path: Path) -> Pylock:
        return TestExtraAndGroupMembershipMarkers._lock(
            tmp_path,
            root=self._ROOT,
            members=self._MEMBERS,
            inputs=ResolveInputs(
                base_group="main",
                build_group="build",
                conflicts=(_groups_conflict("main", "build"),),
            ),
        )

    def test_each_side_gates_on_its_own_name_and_negates_the_other(
        self, tmp_path: Path
    ) -> None:
        """Naming both is what keeps a co-selecting installer to the overlap."""
        markers = _pylock_markers(self._lock(tmp_path))

        assert markers["core"] is not None
        assert '"main" in dependency_groups' in markers["core"]
        assert '"build" not in dependency_groups' in markers["core"]

        assert markers["builder"] is not None
        assert '"build" in dependency_groups' in markers["builder"]
        assert '"main" not in dependency_groups' in markers["builder"]

    def test_an_installer_gets_one_side_or_the_other(self, tmp_path: Path) -> None:
        """The point of the declaration: the two never install together."""
        pylock = self._lock(tmp_path)

        assert _pylock_selected(pylock) == {"core"}
        assert _pylock_selected(pylock, dependency_groups=["main"]) == {"core"}
        assert _pylock_selected(pylock, dependency_groups=["build"]) == {"builder"}

        # Asking for both is the context the declaration says cannot exist,
        # and each side's negation is what leaves it holding neither.
        assert _pylock_selected(pylock, dependency_groups=["main", "build"]) == set()

    def test_the_lock_offers_both_names(self, tmp_path: Path) -> None:
        """Only the project's own dependencies are a default install."""
        pylock = self._lock(tmp_path)

        assert pylock.dependency_groups == ("build", "main")
        assert pylock.default_groups == ("main",)


class TestConfiguredGroupConflictDivergentPins:
    """A configured group conflict puts two pins for one package in a lock."""

    _ROOT = (
        '[project]\nname = "app"\nversion = "1.0"\n'
        'dependencies = ["packaging<24"]\n'
        '[build-system]\nrequires = ["packaging>=24"]\n'
    )

    @pytest.fixture
    def packaging_releases(self) -> FakeFetchPort:
        releases = [
            make_wheel(
                version,
                package="packaging",
                url=f"https://example.com/packaging-{version}.whl",
                hashes=(("sha256", "a" * 64),),
            )
            for version in ("23.2", "24.2")
        ]
        return make_coordinator(releases, package="packaging", auto_metadata=True)

    @pytest.fixture
    def split_lock(self, tmp_path: Path, packaging_releases: FakeFetchPort) -> Pylock:
        """Resolve against an index carrying both versions, and emit the lock."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._ROOT)
        inputs = ResolveInputs(
            base_group="main",
            build_group="build",
            conflicts=(_groups_conflict("main", "build"),),
        )

        with _use_fetch_port(packaging_releases):
            result = _resolved(pyproject, inputs=inputs)

        pylock = build_pylock(
            build_lock_input(result, inputs=inputs), lock_dir=tmp_path
        )
        pylock.validate()
        return pylock

    def test_without_the_conflict_one_version_space_cannot_hold_both(
        self, tmp_path: Path, packaging_releases: FakeFetchPort
    ) -> None:
        """Co-resolution is the default, and this project has no solution."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(self._ROOT)

        with _use_fetch_port(packaging_releases), pytest.raises(ResolutionError):
            _resolved(
                pyproject,
                inputs=ResolveInputs(base_group="main", build_group="build"),
            )

    def test_the_conflict_gives_each_side_its_own_pin(self, split_lock: Pylock) -> None:
        """Two entries for one name, disjoint on the group clause."""
        entries = sorted(
            (str(pkg.version), str(pkg.marker))
            for pkg in split_lock.packages
            if str(pkg.name) == "packaging"
        )
        assert len(entries) == 2

        runtime, build = entries
        assert runtime[0] == "23.2"
        assert '"main" in dependency_groups' in runtime[1]
        assert build[0] == "24.2"
        assert '"build" in dependency_groups' in build[1]

    def test_an_installer_gets_the_right_one(self, split_lock: Pylock) -> None:
        """The default and main selections use the runtime version."""
        for groups, expected in (
            (None, "23.2"),
            (["main"], "23.2"),
            (["build"], "24.2"),
        ):
            ((package, _),) = split_lock.select(dependency_groups=groups)
            assert str(package.version) == expected


class TestBuildConfigPlumbing:
    """Local builds inherit the caller's resolution settings.

    Only a dynamic-metadata source reaches a build: the static reader
    returns ``None`` for it, so materialising the source falls through to
    ``build_backend.extract_metadata``, which refuses without a config.
    The backend run itself is stubbed, so no build venv is created.
    """

    def _project(self, tmp_path: Path) -> Path:
        """Write a project whose only dependency is a dynamic local source."""
        source = tmp_path / "dyn"
        source.mkdir()
        (source / "pyproject.toml").write_text(
            '[project]\nname = "dyn"\ndynamic = ["version"]\n', encoding="utf-8"
        )

        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(
            '[project]\nname = "proj"\nversion = "0"\ndependencies = ["dyn"]\n',
            encoding="utf-8",
        )
        return pyproject

    def test_dynamic_local_source_builds_under_the_project_config(
        self, tmp_path: Path
    ) -> None:
        """``resolve_for_targets`` hands its own settings to the build."""
        pyproject = self._project(tmp_path)
        inputs = ResolveInputs(
            local_sources=(LocalSource("dyn", str(tmp_path / "dyn")),)
        )
        built = WheelMetadata(name="dyn", version=Version("7.0"))

        with patch(
            "nab_project._build.runner.run_build_backend", return_value=built
        ) as runner:
            result = resolve_for_targets(
                pyproject,
                _NoIndexTransport(),
                targets=(ResolveTarget.for_host(),),
                inputs=inputs,
                cache_dir=tmp_path / "cache",
            )

        assert result.success
        assert _pins(result) == {"dyn": Version("7.0")}

        assert runner.call_args.kwargs["config"] == inputs


class TestTrustUnverifiedSdistDeps:
    """``dist-policy.trust-unverified-deps`` reaches the resolve.

    ``foo`` is served only as an sdist, its ``PKG-INFO`` predates :pep:`643`, and it
    carries no ``pyproject.toml`` to fall back on. ``build-policy = "never"`` then bars
    the build, so the flag decides whether ``foo``'s ``Requires-Dist`` line is read.
    """

    _PKG_INFO = "Metadata-Version: 2.1\nName: foo\nVersion: 1.0\nRequires-Dist: bar\n"

    @classmethod
    def _coordinator(cls) -> FakeFetchPort:
        """An index serving ``foo`` as a lone sdist and ``bar`` as a wheel."""
        sdist = make_sdist("1.0", package="foo")
        return make_coordinator(
            listings={"foo": [sdist], "bar": _index_wheels("bar", "1.0")},
            sdist_pkg_info=cls._PKG_INFO,
            auto_metadata=True,
        )

    def _resolve(self, tmp_path: Path, *, trust: bool) -> ResolveResult:
        """Resolve the project against that index, with the opt-out set to ``trust``."""
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text('[project]\nname = "proj"\ndependencies = ["foo"]\n')
        coordinator = self._coordinator()

        with _use_fetch_port(coordinator):
            return _resolved(
                pyproject,
                inputs=ResolveInputs(
                    build_policy=BuildPolicy.NEVER,
                    dist_policy=DistPolicy.WHEEL_OR_SDIST,
                    trust_unverified_sdist_deps=trust,
                ),
            )

    def test_trusting_the_pkg_info_reads_its_requires_dist(
        self, tmp_path: Path
    ) -> None:
        """With the opt-out set, ``foo``'s unverified ``Requires-Dist`` is honoured."""
        result = self._resolve(tmp_path, trust=True)

        assert _pins(result) == {"foo": Version("1.0"), "bar": Version("1.0")}

    def test_without_the_opt_out_the_sdist_has_no_usable_metadata(
        self, tmp_path: Path
    ) -> None:
        """With the opt-out off, the pre-2.2 ``PKG-INFO`` supplies nothing.

        The sdist's own reason lands in the detailed diagnostics block, the one
        ``nab lock -v`` prints, not in ``str(exc)``.
        """
        with pytest.raises(ResolutionError) as info:
            self._resolve(tmp_path, trust=False)

        detail = error_message(info.value).render(verbose=True)
        assert (
            "foo==1.0 sdist has dynamic dependencies and no static"
            " pyproject.toml fallback" in detail
        )


class TestPyprojectParsedOnce:
    """Every table a resolve reads comes off one parse of the file."""

    def test_a_specific_resolve_parses_the_pyproject_once(
        self,
        record_parses: Callable[[], AbstractContextManager[list[str]]],
        tmp_path: Path,
    ) -> None:
        """Dependencies, groups, extras, name and build requires share a parse."""
        body = (
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
            "[project.optional-dependencies]\n"
            "cpu = []\n"
            "[dependency-groups]\n"
            "dev = []\n"
            "[build-system]\n"
            'requires = []\nbuild-backend = "hatchling.build"\n'
        )
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(body.encode())

        with record_parses() as parsed:
            _resolved(
                pyproject,
                inputs=ResolveInputs(base_group="runtime", build_group="build"),
            )

        assert parsed.count(body) == 1

    def test_a_build_requirements_resolve_parses_the_pyproject_once(
        self,
        record_parses: Callable[[], AbstractContextManager[list[str]]],
        tmp_path: Path,
    ) -> None:
        """The build-requirements path reads its one table off that parse too."""
        body = (
            '[project]\nname = "x"\nversion = "0"\ndependencies = []\n'
            "[build-system]\n"
            'requires = []\nbuild-backend = "hatchling.build"\n'
        )
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_bytes(body.encode())

        with record_parses() as parsed:
            resolve_for_targets(
                pyproject,
                _NoIndexTransport(),
                targets=(ResolveTarget.for_host(),),
                inputs=ResolveInputs(),
                build_requirements=True,
            ).raise_for_failure()

        assert parsed.count(body) == 1


@pytest.mark.parametrize("width", [None, 3], ids=["default", "explicit"])
def test_the_coordinator_receives_the_selected_width(
    tmp_path: Path, width: int | None
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname = "x"\nversion = "0"\ndependencies = []\n')
    options: _ResolveOptions = {} if width is None else {"max_concurrency": width}

    with patch(
        "nab_project.resolve.FetchCoordinator", wraps=FetchCoordinator
    ) as coordinator:
        result = _resolved(project, **options)

    assert _pins(result) == {}
    coordinator.assert_called_once()
    arguments = coordinator.call_args.kwargs
    assert arguments["start_on_demand"] is True
    assert arguments["max_concurrency"] == (
        DEFAULT_MAX_CONCURRENCY if width is None else width
    )


@pytest.mark.parametrize(
    "error_type",
    [ResolutionLimitError, ResolutionStalledError, ResolutionInvariantError],
)
def test_terminal_solver_graphs_do_not_acquire_no_versions_diagnostics(
    error_type: type[ResolutionTerminatedError],
) -> None:
    provider = Provider(make_release_coordinator([("missing-pkg", "1", False, [])]))
    bounds = VersionRange.singleton(Version("2"))
    assert provider.choose_version("missing-pkg", bounds) is None
    assert provider.get_no_versions_reason("missing-pkg", bounds) is not None
    clause = Incompatibility(
        [Term("missing-pkg", bounds, positive=True)],
        cause=IncompatibilityCause.NO_VERSIONS,
    )
    error = error_type("solver stopped", clause)

    _augment_resolution_error(error, provider)

    assert str(error) == "solver stopped"
    assert error_message(error).render(verbose=True) == "solver stopped"
