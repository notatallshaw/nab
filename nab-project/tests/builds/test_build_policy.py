"""Build policy for host and declared-platform targets.

A declared platform or implementation needs an explicit universal dependency
assertion for host builds. Changing only Python warns instead.
"""

from __future__ import annotations

import pytest

from nab_project.build_policy import enforce_build_policy_for_targets
from nab_provider.errors import ConfigError
from nab_provider.overrides import IndexOverride
from nab_provider.policy import BuildPolicy
from nab_provider.targets.matrix import (
    Matrix,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import pkg_override

MATRIX = Matrix(python="==3.12", platforms=(PlatformSpec("linux_x86_64"),))
DECLARED = MATRIX.expand()


@pytest.mark.parametrize(
    "targets", [None, [ResolveTarget.for_host()]], ids=["implicit", "explicit"]
)
def test_the_host_target_keeps_the_declared_policy(
    targets: list[ResolveTarget] | None,
) -> None:
    assert (
        enforce_build_policy_for_targets(
            targets=targets,
            build_policy=BuildPolicy.BUILD_LOCAL,
            build_policy_set=True,
            package_overrides=(),
            index_overrides={},
        )
        is BuildPolicy.BUILD_LOCAL
    )


def test_a_host_python_retarget_warns_and_permits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The machine is still the host, so a build can run and only warns."""
    permitted = enforce_build_policy_for_targets(
        targets=[ResolveTarget.for_host_python("3.11")],
        build_policy=BuildPolicy.BUILD_LOCAL,
        build_policy_set=True,
        package_overrides=(),
        index_overrides={},
    )

    assert permitted is BuildPolicy.BUILD_LOCAL
    assert "a build would run on the host interpreter" in caplog.text


@pytest.mark.parametrize(
    ("package_policy", "index_policy", "enabling_override"),
    [
        pytest.param(None, None, None, id="project-only"),
        pytest.param(BuildPolicy.NEVER, BuildPolicy.NEVER, None, id="restrictive"),
        pytest.param(BuildPolicy.BUILD_LOCAL, None, "demo", id="package"),
        pytest.param(None, BuildPolicy.BUILD_REMOTE, "index.private", id="index"),
    ],
)
def test_a_python_retarget_with_global_never_checks_scoped_builds(
    caplog: pytest.LogCaptureFixture,
    package_policy: BuildPolicy | None,
    index_policy: BuildPolicy | None,
    enabling_override: str | None,
) -> None:
    target = ResolveTarget.for_host_python("3.11.1")

    permitted = enforce_build_policy_for_targets(
        targets=[target],
        build_policy=BuildPolicy.NEVER,
        build_policy_set=True,
        package_overrides=(pkg_override("demo", build_policy=package_policy),),
        index_overrides={"private": IndexOverride(build_policy=index_policy)},
    )

    assert permitted is BuildPolicy.NEVER
    if enabling_override is None:
        assert not caplog.records
    else:
        assert "a build would run on the host interpreter" in caplog.text
        assert enabling_override in caplog.text
        assert "at project level" not in caplog.text


@pytest.mark.parametrize("targets", [MATRIX, DECLARED], ids=["matrix", "expanded"])
def test_a_declared_target_forces_never_when_nothing_asks_to_build(
    targets: Matrix | list[ResolveTarget],
) -> None:
    """An unset global defaults to ``never`` rather than failing the project."""
    assert (
        enforce_build_policy_for_targets(
            targets=targets,
            build_policy=BuildPolicy.BUILD_LOCAL,
            build_policy_set=False,
            package_overrides=(pkg_override("demo", build_policy=BuildPolicy.NEVER),),
            index_overrides={"private": IndexOverride()},
        )
        is BuildPolicy.NEVER
    )


def test_an_explicit_global_policy_raises_under_a_declared_target() -> None:
    with pytest.raises(ConfigError, match="got build-policy = 'build-local'"):
        enforce_build_policy_for_targets(
            targets=DECLARED,
            build_policy=BuildPolicy.BUILD_LOCAL,
            build_policy_set=True,
            package_overrides=(),
            index_overrides={},
        )


def test_the_message_names_every_offending_override() -> None:
    """A project reading the error has to know which entry to edit."""
    with pytest.raises(ConfigError) as raised:
        enforce_build_policy_for_targets(
            targets=DECLARED,
            build_policy=BuildPolicy.NEVER,
            build_policy_set=False,
            package_overrides=(
                pkg_override(
                    "demo",
                    build_policy=BuildPolicy.BUILD_REMOTE,
                    source_label="pyproject.toml: packages.'demo'",
                ),
            ),
            index_overrides={
                "private": IndexOverride(build_policy=BuildPolicy.BUILD_LOCAL)
            },
        )

    message = str(raised.value)

    assert "pyproject.toml: packages.'demo' build-policy = 'build-remote'" in message
    assert "index.private build-policy = 'build-local'" in message


def test_one_rule_entry_is_named_once_however_many_it_matches() -> None:
    """A ``match`` list is one declaration, so it is one entry to edit."""
    with pytest.raises(ConfigError) as raised:
        enforce_build_policy_for_targets(
            targets=DECLARED,
            build_policy=BuildPolicy.NEVER,
            build_policy_set=False,
            package_overrides=tuple(
                pkg_override(
                    name,
                    build_policy=BuildPolicy.BUILD_LOCAL,
                    source_label="pyproject.toml: package-rules[0]",
                )
                for name in ("foo", "bar")
            ),
            index_overrides={},
        )

    message = str(raised.value)

    assert "pyproject.toml: package-rules[0] build-policy = 'build-local'" in message
    assert message.count("package-rules[0]") == 1


def test_an_override_with_no_declared_surface_names_its_requirement() -> None:
    """With no source label, the refusal names the override's requirement."""
    with pytest.raises(ConfigError, match=r"got demo>=2 build-policy = 'build-local'"):
        enforce_build_policy_for_targets(
            targets=DECLARED,
            build_policy=BuildPolicy.NEVER,
            build_policy_set=False,
            package_overrides=(
                pkg_override("demo>=2", build_policy=BuildPolicy.BUILD_LOCAL),
            ),
            index_overrides={},
        )


@pytest.mark.parametrize(
    ("global_assumption", "package_assumption", "index_assumption"),
    [
        pytest.param(True, None, None, id="global"),
        pytest.param(False, True, None, id="package"),
        pytest.param(False, None, True, id="index"),
    ],
)
@pytest.mark.parametrize(
    ("build_policy_set", "expected"),
    [
        pytest.param(False, BuildPolicy.NEVER, id="default-never"),
        pytest.param(True, BuildPolicy.BUILD_REMOTE, id="explicit-build"),
    ],
)
def test_a_universal_assertion_preserves_only_an_explicit_global_build_policy(
    *,
    global_assumption: bool,
    package_assumption: bool | None,
    index_assumption: bool | None,
    build_policy_set: bool,
    expected: BuildPolicy,
) -> None:
    permitted = enforce_build_policy_for_targets(
        targets=DECLARED,
        build_policy=BuildPolicy.BUILD_REMOTE,
        build_policy_set=build_policy_set,
        package_overrides=(
            pkg_override("demo", assume_universal_deps=package_assumption),
        ),
        index_overrides={
            "private": IndexOverride(assume_universal_deps=index_assumption)
        },
        assume_universal_deps=global_assumption,
    )

    assert permitted is expected


@pytest.mark.parametrize("scope", ["package", "index"])
def test_a_scoped_build_policy_can_use_a_universal_assertion(scope: str) -> None:
    package_overrides = (
        (pkg_override("demo", build_policy=BuildPolicy.BUILD_REMOTE),)
        if scope == "package"
        else ()
    )
    index_overrides = (
        {"private": IndexOverride(build_policy=BuildPolicy.BUILD_REMOTE)}
        if scope == "index"
        else {}
    )

    permitted = enforce_build_policy_for_targets(
        targets=DECLARED,
        build_policy=BuildPolicy.BUILD_LOCAL,
        build_policy_set=False,
        package_overrides=package_overrides,
        index_overrides=index_overrides,
        assume_universal_deps=True,
    )

    assert permitted is BuildPolicy.NEVER


def test_false_assertions_do_not_authorize_host_builds() -> None:
    with pytest.raises(ConfigError, match="assume-universal-deps = true"):
        enforce_build_policy_for_targets(
            targets=DECLARED,
            build_policy=BuildPolicy.BUILD_REMOTE,
            build_policy_set=True,
            package_overrides=(pkg_override("demo", assume_universal_deps=False),),
            index_overrides={"private": IndexOverride(assume_universal_deps=False)},
        )
