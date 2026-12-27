"""Deterministic universal-lock regression scenarios."""

from __future__ import annotations

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from nab_project.build_policy import enforce_build_policy_for_targets
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.pylock import build_pylock
from nab_project.lockfile.validate import resolve_dependency_references
from nab_project.resolve import build_lock_input, resolve_with_coordinator
from nab_provider.index.files import WheelFile
from nab_provider.policy import BuildPolicy, ResolutionStrategy
from nab_provider.targets.matrix import Matrix
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_coordinator

from .wheels import wheel_index

_PLATFORM_WHEEL_SHA256 = (
    "170f4c280ebc110a306ff320681729df2ce8545154e5c829c1e8b182cf2fff79"
)


@pytest.mark.parametrize(
    ("strategy", "expected"),
    [
        (ResolutionStrategy.HIGHEST, ("1.2.0", "1.2.0", "1.2.0")),
        (ResolutionStrategy.LOWEST, ("1.0.0", "1.1.0", "1.2.0")),
    ],
)
def test_overlapping_root_markers_cover_each_python_partition(
    strategy: ResolutionStrategy, expected: tuple[str, ...]
) -> None:
    """Exercise every root-marker partition with a finite Python witness.

    Python 3.12, 3.13, and 3.14 cover the three marker partitions. The package
    retains its ``Requires-Python >=3.12`` condition and uses wheels only because
    artifact choice is outside the marker invariant.
    """
    versions = ("1.0.0", "1.1.0", "1.2.0")
    coordinator = wheel_index(
        {"a": dict.fromkeys(versions, ())}, requires_python=">=3.12"
    )
    python = ">=3.12,<3.15"
    targets = Matrix(
        python=python,
        platforms=(PlatformSpec("linux_x86_64"),),
        python_order="asc",
    ).expand()
    requirements = [
        Requirement("a>=1.0.0; python_version < '3.13'"),
        Requirement("a>=1.1.0; python_version >= '3.13'"),
        Requirement("a>=1.2.0; python_version >= '3.14'"),
    ]
    inputs = ResolveInputs(requires_python=python, resolution=strategy)

    result = resolve_with_coordinator(
        coordinator,
        targets,
        requirements,
        inputs=inputs,
    )

    assert result.success
    assert [item.target.label for item in result.target_results] == [
        "py312-linux_x86_64",
        "py313-linux_x86_64",
        "py314-linux_x86_64",
    ]

    pylock = build_pylock(build_lock_input(result, inputs=inputs))
    pylock.validate()
    assert len(pylock.environments) == len(targets) == 3
    assert len(pylock.packages) == len(set(expected))
    if strategy is ResolutionStrategy.HIGHEST:
        assert pylock.packages[0].marker is None

    for item, version in zip(result.target_results, expected, strict=True):
        target = item.target
        assert item.pins == {"a": Version(version)}
        assert (
            sum(marker.evaluate(target.marker_env) for marker in pylock.environments)
            == 1
        )
        ((package, _),) = pylock.select(
            environment=target.marker_env, tags=target.tags.ordered
        )
        assert (package.name, str(package.version), str(package.requires_python)) == (
            "a",
            version,
            ">=3.12",
        )


def test_transitive_prerelease_admission_stays_in_its_fork() -> None:
    """Keep explicit prerelease admission local to the matching target."""
    coordinator = wheel_index(
        {
            "a": {
                "1.0.0": (
                    "c>=2.0.0b1 ; sys_platform == 'linux'",
                    "c==1.0.0 ; sys_platform != 'linux'",
                )
            },
            "c": {"1.0.0": (), "2.0.0b1": ()},
        }
    )
    project_python = ">=3.12"
    witness_python = ">=3.12,<3.13"
    targets = Matrix(
        python=witness_python,
        platforms=(
            PlatformSpec("linux_x86_64"),
            PlatformSpec("windows_amd64"),
        ),
    ).expand()
    inputs = ResolveInputs(requires_python=project_python)

    result = resolve_with_coordinator(
        coordinator,
        targets,
        [Requirement("a")],
        inputs=inputs,
    )

    assert result.success
    assert {
        target_result.target.label: target_result.pins
        for target_result in result.target_results
    } == {
        "py312-linux_x86_64": {
            "a": Version("1.0.0"),
            "c": Version("2.0.0b1"),
        },
        "py312-windows_amd64": {
            "a": Version("1.0.0"),
            "c": Version("1.0.0"),
        },
    }

    pylock = build_pylock(build_lock_input(result, inputs=inputs))
    pylock.validate()
    assert len(pylock.environments) == len(targets) == 2
    for target in targets:
        assert (
            sum(marker.evaluate(target.marker_env) for marker in pylock.environments)
            == 1
        )

    a_packages = [package for package in pylock.packages if str(package.name) == "a"]
    assert [(str(package.version), package.marker) for package in a_packages] == [
        ("1.0.0", None)
    ]
    assert list(a_packages[0].dependencies or ()) == [
        {"name": "c", "version": "1.0.0"},
        {"name": "c", "version": "2.0.0b1"},
    ]
    c_packages = [package for package in pylock.packages if str(package.name) == "c"]
    assert len(c_packages) == 2
    assert {str(package.version) for package in c_packages} == {"1.0.0", "2.0.0b1"}
    expected_c = {
        "linux_x86_64": "2.0.0b1",
        "windows_amd64": "1.0.0",
    }
    for target in targets:
        matching_c = [
            package
            for package in c_packages
            if package.marker is None or package.marker.evaluate(target.marker_env)
        ]
        assert len(matching_c) == 1
        assert str(matching_c[0].version) == expected_c[target.platform_id]


def test_conditional_dependency_stays_in_its_package_fork() -> None:
    linux_dependency = "b ; sys_platform == 'linux'"
    coordinator = wheel_index(
        {
            "a": {"1.0.0": (linux_dependency,), "2.0.0": (linux_dependency,)},
            "b": {"1.0.0": ()},
        }
    )
    project_python = ">=3.12"
    witness_python = ">=3.12,<3.13"
    targets = Matrix(
        python=witness_python,
        platforms=(
            PlatformSpec("linux_x86_64"),
            PlatformSpec("macos_arm64"),
        ),
    ).expand()
    inputs = ResolveInputs(requires_python=project_python)

    result = resolve_with_coordinator(
        coordinator,
        targets,
        [
            Requirement("a>=2 ; sys_platform == 'linux'"),
            Requirement("a<2 ; sys_platform == 'darwin'"),
        ],
        inputs=inputs,
    )

    assert result.success
    assert {
        target_result.target.label: target_result.pins
        for target_result in result.target_results
    } == {
        "py312-linux_x86_64": {
            "a": Version("2.0.0"),
            "b": Version("1.0.0"),
        },
        "py312-macos_arm64": {"a": Version("1.0.0")},
    }

    pylock = build_pylock(build_lock_input(result, inputs=inputs))
    pylock.validate()
    assert len(pylock.environments) == len(targets) == 2
    for target in targets:
        assert (
            sum(marker.evaluate(target.marker_env) for marker in pylock.environments)
            == 1
        )

    a_packages = [package for package in pylock.packages if str(package.name) == "a"]
    assert len(a_packages) == 2
    assert {str(package.version) for package in a_packages} == {"1.0.0", "2.0.0"}
    a_by_version = {str(package.version): package for package in a_packages}
    assert list(a_by_version["1.0.0"].dependencies or ()) == []
    assert list(a_by_version["2.0.0"].dependencies or ()) == [{"name": "b"}]

    b_packages = [package for package in pylock.packages if str(package.name) == "b"]
    assert len(b_packages) == 1
    assert str(b_packages[0].version) == "1.0.0"
    assert b_packages[0].marker is not None

    expected_packages = {
        "linux_x86_64": [("a", "2.0.0"), ("b", "1.0.0")],
        "macos_arm64": [("a", "1.0.0")],
    }
    for target in targets:
        matching_packages = sorted(
            (str(package.name), str(package.version))
            for package in pylock.packages
            if package.marker is None or package.marker.evaluate(target.marker_env)
        )
        assert matching_packages == expected_packages[target.platform_id]


def test_platform_marked_root_keeps_its_compatible_wheel() -> None:
    wheel = WheelFile(
        filename="win_only-1.0.0-cp312-abi3-win_amd64.whl",
        url=("https://example.invalid/win_only-1.0.0-cp312-abi3-win_amd64.whl"),
        version="1.0.0",
        requires_python=None,
        has_metadata=True,
        upload_time=None,
        hashes=(("sha256", _PLATFORM_WHEEL_SHA256),),
    )
    coordinator = make_coordinator(
        listings={"win-only": [wheel]},
        auto_metadata=True,
    )
    project_python = ">=3.12"
    targets = Matrix(
        python=">=3.12,<3.13",
        platforms=(
            PlatformSpec("linux_x86_64"),
            PlatformSpec("windows_amd64"),
        ),
    ).expand()
    root = Requirement("win-only ; sys_platform == 'win32'")
    inputs = ResolveInputs(requires_python=project_python)
    build_policy = enforce_build_policy_for_targets(
        targets=targets,
        build_policy=inputs.build_policy,
        build_policy_set=False,
        package_overrides=inputs.package_overrides,
        index_overrides=inputs.index_overrides,
    )
    assert build_policy is BuildPolicy.NEVER
    inputs = inputs.replace(build_policy=build_policy)

    result = resolve_with_coordinator(
        coordinator,
        targets,
        [root],
        inputs=inputs,
    )

    assert result.success
    assert {
        target_result.target.label: target_result.pins
        for target_result in result.target_results
    } == {
        "py312-linux_x86_64": {},
        "py312-windows_amd64": {"win-only": Version("1.0.0")},
    }
    assert root.marker is not None
    assert {
        target_result.target.label: (
            [("win-only", str(target_result.pins["win-only"]))]
            if root.marker.evaluate(target_result.target.marker_env)
            else []
        )
        for target_result in result.target_results
    } == {
        "py312-linux_x86_64": [],
        "py312-windows_amd64": [("win-only", "1.0.0")],
    }
    assert all(
        target_result.lock is not None and not target_result.lock.dependencies
        for target_result in result.target_results
    )

    pylock = build_pylock(build_lock_input(result, inputs=inputs))
    pylock.validate()
    assert pylock.requires_python is not None
    assert str(pylock.requires_python) == project_python
    assert len(pylock.environments) == len(targets) == 2
    marker_witnesses = [
        frozenset(
            target.label for target in targets if marker.evaluate(target.marker_env)
        )
        for marker in pylock.environments
    ]
    assert set(marker_witnesses) == {
        frozenset({"py312-linux_x86_64"}),
        frozenset({"py312-windows_amd64"}),
    }

    assert [
        (str(package.name), str(package.version)) for package in pylock.packages
    ] == [("win-only", "1.0.0")]
    (package,) = pylock.packages
    assert package.marker is not None
    assert {
        target.label: package.marker.evaluate(target.marker_env) for target in targets
    } == {
        "py312-linux_x86_64": False,
        "py312-windows_amd64": True,
    }
    assert list(package.dependencies or ()) == []
    assert package.sdist is None
    assert [
        (locked_wheel.filename, dict(locked_wheel.hashes))
        for locked_wheel in package.wheels or ()
    ] == [
        (
            "win_only-1.0.0-cp312-abi3-win_amd64.whl",
            {"sha256": _PLATFORM_WHEEL_SHA256},
        )
    ]


def test_platform_and_implementation_forks_keep_transitive_dependencies() -> None:
    """Resolve nested platform and interpreter forks into one lock."""
    python = ">=3.12,<3.13"
    coordinator = wheel_index(
        {
            "a": {
                "1.0.0": (
                    "b>=2 ; implementation_name == 'cpython'",
                    "b<2 ; implementation_name == 'pypy'",
                ),
                "2.0.0": (),
            },
            "b": {
                "1.0.0": (
                    "c ; sys_platform == 'linux' or implementation_name == 'pypy'",
                ),
                "2.0.0": (),
            },
            "c": {"1.0.0": ()},
        },
        requires_python=python,
    )
    targets = Matrix(
        python=python,
        platforms=(
            PlatformSpec("linux_x86_64"),
            PlatformSpec("macos_arm64"),
        ),
        implementations=("cpython", "pypy"),
    ).expand()
    inputs = ResolveInputs(requires_python=python)

    result = resolve_with_coordinator(
        coordinator,
        targets,
        [
            Requirement("a>=2 ; sys_platform == 'linux'"),
            Requirement("a<2 ; sys_platform == 'darwin'"),
        ],
        inputs=inputs,
    )

    assert result.success
    assert {
        target_result.target.label: target_result.pins
        for target_result in result.target_results
    } == {
        "py312-linux_x86_64": {"a": Version("2.0.0")},
        "pp312-linux_x86_64": {"a": Version("2.0.0")},
        "py312-macos_arm64": {
            "a": Version("1.0.0"),
            "b": Version("2.0.0"),
        },
        "pp312-macos_arm64": {
            "a": Version("1.0.0"),
            "b": Version("1.0.0"),
            "c": Version("1.0.0"),
        },
    }

    pylock = build_pylock(build_lock_input(result, inputs=inputs))
    pylock.validate()
    assert pylock.environments is not None
    assert len(pylock.environments) == len(targets) == 4
    assert {
        frozenset(
            target.label for target in targets if marker.evaluate(target.marker_env)
        )
        for marker in pylock.environments
    } == {
        frozenset({"py312-linux_x86_64"}),
        frozenset({"pp312-linux_x86_64"}),
        frozenset({"py312-macos_arm64"}),
        frozenset({"pp312-macos_arm64"}),
    }

    pins = [(str(package.name), str(package.version)) for package in pylock.packages]
    references = resolve_dependency_references(pylock)
    assert {
        (pins[parent], pins[child])
        for parent, children in references.items()
        for child in children
    } == {
        (("a", "1.0.0"), ("b", "1.0.0")),
        (("a", "1.0.0"), ("b", "2.0.0")),
        (("b", "1.0.0"), ("c", "1.0.0")),
    }

    for item in result.target_results:
        target = item.target
        selected = pylock.select(
            environment=target.marker_env, tags=target.tags.ordered
        )
        assert {package.name: package.version for package, _ in selected} == item.pins
