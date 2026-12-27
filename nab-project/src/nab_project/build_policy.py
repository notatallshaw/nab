"""The build policy a planned set of resolve targets permits."""

from __future__ import annotations

__lazy_modules__ = (
    "nab_provider.errors",
    "nab_provider.policy",
    "nab_provider.targets.matrix",
    "nab_provider.targets.model",
    "nab_resolver.diagnostics",
)

import logging
from typing import TYPE_CHECKING

from nab_provider.errors import ConfigError
from nab_provider.policy import BuildPolicy
from nab_provider.targets.matrix import Matrix
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from nab_provider.overrides import IndexOverride, PackageOverride
    from nab_provider.targets.model import ResolveTarget

    from .inputs import ResolveInputs

__all__ = ["builds_remote_sdists", "enforce_build_policy_for_targets"]

_logger = logging.getLogger(__name__)


def builds_remote_sdists(
    inputs: ResolveInputs | None, *, release: tuple[str, str] | None = None
) -> bool:
    """Check whether the configuration permits any remote builds.

    Supply a canonical name and version to narrow the package rules to one
    release. Project and index policies can still permit a build. The provider
    decides the effective policy for the serving index and target.
    """
    if inputs is None:
        return False
    if inputs.build_policy is BuildPolicy.BUILD_REMOTE:
        return True

    for override in inputs.package_overrides:
        if override.build_policy is not BuildPolicy.BUILD_REMOTE:
            continue
        if release is None:
            return True

        package, version = release
        if override.name == package and version in override.version_range:
            return True

    return any(
        override.build_policy is BuildPolicy.BUILD_REMOTE
        for override in inputs.index_overrides.values()
    )


def enforce_build_policy_for_targets(
    *,
    targets: Sequence[ResolveTarget] | Matrix | None,
    build_policy: BuildPolicy,
    build_policy_set: bool,
    package_overrides: Sequence[PackageOverride],
    index_overrides: Mapping[str, IndexOverride],
    assume_universal_deps: bool = False,
) -> BuildPolicy:
    """Return the build policy the planned targets permit, or raise.

    A PEP 517 backend only ever runs on the host interpreter, so what a
    build reports is the host's metadata.  Two tiers follow:

    * A target declaring a ``platform`` or ``implementation`` defaults to
      ``never``. Explicit build policies require an ``assume-universal-deps``
      assertion; the provider checks its effective value for each candidate.
    * A Python-only target keeps the selected policy. Warn about host metadata
      when the project or a scoped override permits a build.

    Pass ``None`` for the host default. A matrix declares a platform for
    every target, so its build policy can be checked before expansion.
    """
    if targets is None:
        return build_policy

    if isinstance(targets, Matrix) or any(
        target.platform_spec is not None for target in targets
    ):
        universal_assertion = (
            assume_universal_deps
            or any(rule.assume_universal_deps is True for rule in package_overrides)
            or any(
                rule.assume_universal_deps is True for rule in index_overrides.values()
            )
        )
        offending = _explicit_host_builds(
            build_policy_set=build_policy_set,
            build_policy=build_policy,
            package_overrides=package_overrides,
            index_overrides=index_overrides,
        )
        if offending and not universal_assertion:
            report = DiagnosticMessage(
                (
                    "a declared target requires assume-universal-deps = true "
                    f"to use host-built metadata; got {', '.join(offending)}. "
                    "A PEP 517 backend runs "
                    "on the host and reports the host's metadata, not the target's."
                ),
                suggestions=(
                    Suggestion(
                        "remove the setting (it defaults to 'never' for a declared "
                        "target) or set it to 'never'.  Remove the whole entry "
                        "where build-policy is its only key."
                    ),
                ),
            )
            raise ConfigError(report)

        if build_policy_set and universal_assertion:
            return build_policy
        return BuildPolicy.NEVER

    retargeted = next((target for target in targets if not target.host_faithful), None)
    if retargeted is None:
        return build_policy

    suggestions = []
    if build_policy is not BuildPolicy.NEVER:
        suggestions.append(Suggestion("set build-policy = 'never' at project level"))

    scoped_builds = _explicit_host_builds(
        build_policy_set=False,
        build_policy=build_policy,
        package_overrides=package_overrides,
        index_overrides=index_overrides,
    )
    if scoped_builds:
        suggestions.append(
            Suggestion(
                "set build-policy = 'never' in the overrides allowing builds "
                f"({', '.join(scoped_builds)})"
            )
        )

    if suggestions:
        _logger.warning(
            DiagnosticMessage(
                (
                    f"the resolve targets Python {retargeted.python_full_version} but "
                    "a build would run on the host interpreter and report its metadata"
                ),
                suggestions=tuple(suggestions),
            )
        )

    return build_policy


def _explicit_host_builds(
    *,
    build_policy_set: bool,
    build_policy: BuildPolicy,
    package_overrides: Sequence[PackageOverride],
    index_overrides: Mapping[str, IndexOverride],
) -> list[str]:
    """Name every surface that explicitly asks for a non-``never`` build.

    An unset global is not offending: ``build-policy`` defaults to
    ``never`` for a target that forbids host builds rather than failing a
    project that never mentioned it.

    A per-package entry is named by the surface it was declared on, so a
    ``[[package-rules]]`` entry matching several requirements is named once.
    """
    offending: list[str] = []
    if build_policy_set and build_policy is not BuildPolicy.NEVER:
        offending.append(f"build-policy = {build_policy.value!r}")

    for pkg in package_overrides:
        bp = pkg.build_policy
        if bp is not None and bp is not BuildPolicy.NEVER:
            # Only an entry parsed from a config file carries a label.
            surface = pkg.source_label or str(pkg.requirement)
            entry = f"{surface} build-policy = {bp.value!r}"
            if entry not in offending:
                offending.append(entry)

    for name, index_override in index_overrides.items():
        bp = index_override.build_policy
        if bp is not None and bp is not BuildPolicy.NEVER:
            offending.append(f"index.{name} build-policy = {bp.value!r}")

    return offending
