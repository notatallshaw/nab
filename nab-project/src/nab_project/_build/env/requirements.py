"""Resolve and acquire the wheels for an isolated source build."""

from __future__ import annotations

__lazy_modules__ = (
    "asyncio",
    "concurrent.futures",
    "email",
    "nab_index.archive.extract",
    "nab_index.cache",
    "nab_index.http.urllib3",
    "nab_index.wheel.metadata",
    "nab_markersets.markersets",
    "nab_project._build.env.workdir",
    "nab_project._resolve.cache",
    "nab_project.download",
    "nab_project.lockfile",
    "nab_project.toml_writer",
    "nab_provider.errors",
    "nab_provider.fetch_port",
    "nab_provider.metadata",
    "nab_provider.policy",
    "nab_provider.requirements.pep508",
    "nab_provider.requirements.project",
    "nab_provider.sources.vcs_admission",
    "nab_provider.targets.environment",
    "nab_provider.targets.markers",
    "nab_provider.targets.model",
    "nab_provider.targets.tags",
    "nab_resolver.diagnostics",
    "packaging.specifiers",
    "packaging.utils",
    "packaging.version",
    "pathlib",
)

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from email import message_from_string
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version

from nab_candidates.records import Record, replace_record
from nab_index.archive.extract import extract_sdist_archive
from nab_index.cache import BuildWheelCache, OnDiskCache
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_index.urls import strip_userinfo
from nab_index.wheel.metadata import read_wheel_metadata
from nab_markersets.markersets import variable_names
from nab_provider.errors import (
    IndexAccessError,
    MissingExtraError,
    UnsupportedWheelError,
)
from nab_provider.fetch_port import PrefetchSettings
from nab_provider.metadata import validate_specifier_versions
from nab_provider.overrides import PackageOverride
from nab_provider.policy import BuildPolicy, DistPolicy
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.requirements.project import InvalidProjectRequirementError
from nab_provider.sources.vcs_admission import UnsupportedVcsError
from nab_provider.targets.environment import (
    UnevaluableMarkerError,
    host_environment,
)
from nab_provider.targets.markers import (
    IntractableMarkerError,
    dependency_marker_holds,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import TagSet
from nab_resolver.diagnostics import error_message
from nab_resolver.errors import ResolutionError, ResolutionTerminatedError

from ... import toml_writer
from ..._resolve.cache import current_cache
from ...download import DownloadError, download_lock, iter_artifacts
from ...inputs import ResolveInputs
from ...lockfile.model import IndexPin
from ..errors import BuildBackendError, BuildEnvError
from .workdir import build_tempdir

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from typing import overload

    from typing_extensions import Self

    from nab_index.http.transport import AsyncHttpTransport, HttpResponse
    from nab_provider.overrides import IndexOverride

    from ...lockfile.model import (
        LockInput,
        PinShape,
        SdistArtifact,
        TargetLock,
        WheelArtifact,
    )

logger = logging.getLogger(__name__)


class _OwnedBuildTransport:
    """Close unclaimed build transports and leave used clients with their consumer."""

    def __init__(self, transport: AsyncHttpTransport) -> None:
        self._transport = transport
        self._claimed = False
        self._closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        if not self._claimed:
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(self._close_unclaimed).result()

    def _close_unclaimed(self) -> None:
        """Close the unused client independently of a caller's running loop."""
        asyncio.run(self.aclose())

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        self._claimed = True
        return await self._transport.get(url, headers=headers)

    async def aclose(self) -> None:
        self._claimed = True
        if not self._closed:
            self._closed = True
            await self._transport.aclose()


BuildChain = tuple[str, ...]
"""The builds already in progress beneath the first one, outermost first.

Each entry is a ``_chain_label`` for a build requirement nab is building so
that some other build can run.  The chain is empty for the build a resolve
asks for directly, and gains an entry every time a build requirement has to
be built to populate an env.  Its length is how deep the recursion has gone,
and a repeated entry is a cycle.
"""


def _chain_label(name: str, version: str) -> str:
    """Return a build's chain entry with a canonical package name."""
    return f"{canonicalize_name(name)} {version}"


class _PendingBuild(Record):
    """A build requirement this env has to build before it can install it."""

    __slots__ = __match_args__ = ("name", "version", "sdist")

    name: str
    version: str
    sdist: SdistArtifact

    def __init__(self, *, name: str, version: str, sdist: SdistArtifact) -> None:
        self.name = name
        self.version = version
        self.sdist = sdist

    @property
    def label(self) -> str:
        """The chain entry naming this build."""
        return _chain_label(self.name, self.version)


class _WheelRequiresPythonError(BuildEnvError):
    """A wheel whose Python restriction excludes the host."""

    def __init__(self, spec: SpecifierSet, message: str) -> None:
        super().__init__(message)
        self.spec = spec


class _BuiltRequiresPythonError(_WheelRequiresPythonError):
    """A built release whose Python restriction excludes the host."""

    def __init__(
        self, pending: _PendingBuild, spec: SpecifierSet, message: str
    ) -> None:
        super().__init__(spec, message)
        self.package_override = PackageOverride(
            requirement=parse_requirement(f"{pending.name}=={pending.version}"),
            name=canonicalize_name(pending.name),
            version_range=VersionRange.singleton(pending.version),
            requires_python=str(spec),
        )


class BuildRequirements:
    """Acquire build dependencies for the host interpreter."""

    def __init__(
        self,
        requires: list[str],
        *,
        config: ResolveInputs,
        offline: bool = False,
        source_dir: Path | None = None,
        transport_factory: Callable[[], AsyncHttpTransport] | None = None,
        chain: BuildChain = (),
        cache_dir: Path | None = None,
    ) -> None:
        scope = current_cache.get()
        self.cache_dir = (
            scope.directory if cache_dir is None and scope is not None else cache_dir
        )
        self._requires = list(requires)
        self._config = config
        self._offline = offline
        self._source_dir = source_dir
        self._transport_factory = (
            Urllib3AsyncTransport if transport_factory is None else transport_factory
        )
        self._chain = tuple(chain)

    @property
    def needs_install(self) -> bool:
        """Whether bootstrap requirements need the inner resolver."""
        return needs_build_install(self._requires)

    def resolve_and_download(
        self,
        wheel_dir: Path,
        *,
        extra: list[str] | None = None,
    ) -> list[Path]:
        """Resolve ``requires`` (+ ``extra``) and write wheels under ``wheel_dir``.

        The synthetic project uses only configured indexes, without marker overlays.
        Metadata stays static because building it would bypass the depth budget.

        Retry with a built wheel's Python restriction when it excludes the host.
        """
        requires = list(self._requires)
        if extra:
            requires.extend(extra)

        if self._offline:
            needed = _applicable_requirements(requires)
            if not needed:
                return []

            joined = ", ".join(needed)
            msg = f"build requirements unavailable in offline mode: {joined}"
            raise BuildEnvError(msg)

        synthetic_dir = wheel_dir.parent / "_inner_project"
        synthetic_dir.mkdir(parents=True, exist_ok=True)
        synthetic = synthetic_dir / "pyproject.toml"
        synthetic.write_text(_render_synthetic_pyproject(requires), encoding="utf-8")

        inner_inputs = _inner_resolve_inputs(
            self._config, dist_policy=DistPolicy.WHEEL_OR_SDIST
        )
        # A lone root has no other root requirements to check the first
        # candidate against. Demand can fetch later versions if it is rejected.
        prefetch = (
            PrefetchSettings(root_metadata_versions=1) if len(requires) == 1 else None
        )
        prepared = self._prepared_cache(requires)
        prepared_metadata = None
        if prepared is not None:
            index = self._config.indexes[0]
            prepared_metadata = OnDiskCache(
                prepared, index.url, serialization=index.serialization
            )

        last_rejection: _BuiltRequiresPythonError | None = None
        while True:
            try:
                lock_input = self._resolve_requirements(
                    synthetic,
                    inner_inputs,
                    prefetch=prefetch,
                    prepared_metadata=prepared_metadata,
                )
            except ResolutionTerminatedError:
                raise
            except ResolutionError as exc:
                if last_rejection is not None:
                    raise last_rejection from exc
                raise

            try:
                return self._download_build_wheels(
                    lock_input, wheel_dir, prepared=prepared
                )
            except _BuiltRequiresPythonError as exc:
                # Accumulated restrictions prevent retrying rejected releases.
                last_rejection = exc
                inner_inputs = inner_inputs.replace(
                    package_overrides=(
                        *inner_inputs.package_overrides,
                        exc.package_override,
                    )
                )

    def _prepared_cache(self, requires: list[str]) -> Path | None:
        """Locate this source's prepared inputs within the enclosing resolve."""
        scope = current_cache.get()
        if (
            self._source_dir is None
            or self._chain
            or scope is None
            or scope.preparation is None
        ):
            return None

        return scope.preparation.cache_for(self._source_dir, tuple(requires))

    def _resolve_requirements(
        self,
        synthetic: Path,
        inputs: ResolveInputs,
        *,
        prefetch: PrefetchSettings | None,
        prepared_metadata: OnDiskCache | None = None,
    ) -> LockInput:
        """Resolve build requirements with the Python restrictions learned so far."""
        # Late import: project resolution can itself open a build environment.
        from ...resolve import build_lock_input, resolve_for_targets

        transport = _OwnedBuildTransport(self._transport_factory())
        try:
            with transport:
                result = resolve_for_targets(
                    synthetic,
                    transport,
                    targets=(ResolveTarget.for_host(),),
                    inputs=inputs,
                    cache_dir=self.cache_dir,
                    prefetch_settings=prefetch,
                    prepared_metadata=prepared_metadata,
                )
                result.raise_for_failure()
        except (
            IndexAccessError,
            UnsupportedVcsError,
            NotImplementedError,
            InvalidProjectRequirementError,
            MissingExtraError,
        ) as exc:
            msg = f"build env resolve failed: {exc}"
            raise BuildEnvError(msg) from exc

        return build_lock_input(result, inputs=inputs)

    @classmethod
    def prepare_requirement_metadata(
        cls,
        requirement: str,
        inputs: ResolveInputs,
        directory: Path,
        transport_factory: Callable[[], AsyncHttpTransport],
    ) -> WheelArtifact | None:
        """Prepare sidecars and return a sole compatible wheel if one was selected."""
        requirements = cls(
            [requirement],
            config=inputs,
            transport_factory=transport_factory,
            cache_dir=directory / "cache",
        )
        synthetic = directory / "pyproject.toml"
        synthetic.write_text(
            _render_synthetic_pyproject([requirement]), encoding="utf-8"
        )
        lock = requirements._resolve_requirements(
            synthetic,
            _inner_resolve_inputs(inputs, dist_policy=DistPolicy.WHEEL_ONLY),
            prefetch=PrefetchSettings(
                metadata_versions=0, root_metadata_versions=1, lookahead_versions=0
            ),
        )
        (target,) = lock.targets.values()
        if len(target.pins) != 1:
            return None

        (pin,) = target.pins.values()
        if not isinstance(pin, IndexPin):
            return None

        return target.target.tags.pick(pin.wheels)

    def _download_build_wheels(
        self, lock_input: LockInput, wheel_dir: Path, *, prepared: Path | None = None
    ) -> list[Path]:
        """Download and build one tentative solution without installing any of it."""
        lock_input, to_build = self._plan_install(lock_input)

        wheel_cache = (
            BuildWheelCache(self.cache_dir) if self.cache_dir is not None else None
        )
        try:
            if prepared is not None and wheel_cache is not None:
                _promote_prepared_wheels(
                    lock_input, wheel_cache, BuildWheelCache(prepared)
                )
            download_result = download_lock(
                lock_input,
                self._transport_factory(),
                wheel_dir,
                build_wheel_cache=wheel_cache,
            )
        except DownloadError as exc:
            msg = f"build env download failed: {exc}"
            raise BuildEnvError(msg) from exc

        all_paths = list(download_result.written) + list(download_result.skipped)
        wheels = [p for p in all_paths if p.suffix == ".whl"]
        for wheel in wheels:
            name, version, _build, _tags = parse_wheel_filename(wheel.name)
            _check_wheel_requires_python(
                name, str(version), wheel, self._config.package_overrides
            )
        wheels.extend(
            self._build_requirement(pending, wheel_dir) for pending in to_build
        )
        return wheels

    @property
    def _build_budget(self) -> int:
        """How many more build envs may be opened beneath this one."""
        return self._config.build_requires_depth - len(self._chain)

    def _plan_install(
        self, lock_input: LockInput
    ) -> tuple[LockInput, list[_PendingBuild]]:
        """Select one artifact per pin and identify source builds.

        A written lock can carry several compatible wheels. This copy supplies
        the one wheel to install on the host, or the sdist when this build can
        turn it into a wheel. Report any pin that cannot supply either artifact.
        """
        planned: dict[str, TargetLock] = {}
        to_build: list[_PendingBuild] = []
        for label, lock in lock_input.targets.items():
            pins: dict[str, PinShape] = {}
            for name, pin in lock.pins.items():
                pins[name] = self._planned_pin(pin, lock.target.tags, to_build)
            planned[label] = replace_record(lock, pins=pins)

        return replace_record(lock_input, targets=planned), to_build

    def _planned_pin(
        self, pin: PinShape, tags: TagSet, to_build: list[_PendingBuild]
    ) -> PinShape:
        """Choose the highest-ranked installable wheel or queue its source build.

        The host's tags govern installation. The provider's metadata selection
        can favor a wheel with a :pep:`658` sidecar among otherwise equal wheels.
        """
        if not isinstance(pin, IndexPin):
            return pin

        preferred = tags.pick(pin.wheels) if pin.wheels else None
        if preferred is not None:
            # The sdist goes with the wheels the narrowing drops: nothing
            # installs it, and a bad one would fail the download and take
            # the build with it.
            return pin.replace(wheels=(preferred,), sdist=None)

        label = _chain_label(pin.name, pin.version)
        chain = self._chain

        if pin.sdist is None:
            reason = _no_wheel_clause(self._config, pin, label)
            msg = f"{reason}, and no sdist to build{_chain_suffix(chain)}"
            raise BuildEnvError(msg)

        # A cycle before a depth: raising the depth to walk into a loop is
        # the one piece of advice that cannot help.
        if label in chain:
            msg = f"cyclic build requirement: {' -> '.join([*chain, label])}"
            raise BuildEnvError(msg)

        if self._build_budget <= 0:
            reason = _no_wheel_clause(self._config, pin, label)
            msg = (
                f"{reason}, so satisfying it means building it;"
                " [tool.nab].build-requires-depth is"
                f" {self._config.build_requires_depth}{_chain_suffix(chain)}"
            )
            raise BuildEnvError(msg)

        to_build.append(
            _PendingBuild(name=pin.name, version=pin.version, sdist=pin.sdist)
        )
        return pin.replace(wheels=())

    def _build_requirement(self, pending: _PendingBuild, wheel_dir: Path) -> Path:
        """Build the downloaded sdist of ``pending`` and return the wheel's path.

        The wheel stays beside the downloaded artifacts for the env's lifetime.
        """
        # Late import: ``runner`` imports this module at module load.
        from ..runner import build_wheel_for_install

        label = pending.label
        archive = wheel_dir / pending.sdist.filename
        logger.info("building %s to populate a build env", label)

        try:
            data = archive.read_bytes()
        except OSError as exc:
            msg = f"build requirement {label} could not be read at {archive}: {exc}"
            raise BuildEnvError(msg) from exc

        with build_tempdir("nab-build-req-") as td:
            try:
                source_dir = extract_sdist_archive(data, Path(td))
            except ValueError as exc:
                msg = f"build requirement {label} could not be extracted: {exc}"
                raise BuildEnvError(msg) from exc

            try:
                built = build_wheel_for_install(
                    source_dir,
                    output_dir=wheel_dir,
                    config=self._config,
                    offline=self._offline,
                    chain=(*self._chain, label),
                    transport_factory=self._transport_factory,
                )
            except BuildBackendError as exc:
                report = error_message(exc).prefixed(
                    f"build requirement {label} could not be built: "
                )
                raise BuildEnvError(report) from exc

            _check_built_wheel(pending, built)
            _check_built_requires_python(pending, built, self._config.package_overrides)
            return built


def _check_built_wheel(pending: _PendingBuild, wheel: Path) -> None:
    """Check the built wheel's filename against the pinned release and host tags."""
    try:
        name, version, _build, _tags = parse_wheel_filename(wheel.name)
    except ValueError as exc:
        msg = (
            f"build requirement {pending.label} produced {wheel.name!r},"
            f" which is not a wheel filename: {exc}"
        )
        raise BuildEnvError(msg) from exc

    if name != canonicalize_name(pending.name) or version != Version(pending.version):
        msg = (
            f"build requirement {pending.label} built a wheel whose filename"
            f" names {name}=={version}, not the release the resolve pinned"
        )
        raise BuildEnvError(msg)

    if not TagSet.for_host().accepts(wheel.name):
        msg = (
            f"build requirement {pending.label} produced {wheel.name!r},"
            " which is not compatible with the host"
        )
        raise BuildEnvError(msg)


def _check_built_requires_python(
    pending: _PendingBuild, wheel: Path, overrides: tuple[PackageOverride, ...]
) -> None:
    """Turn a built wheel's Python rejection into a release restriction for retry."""
    try:
        _check_wheel_requires_python(pending.name, pending.version, wheel, overrides)
    except _WheelRequiresPythonError as exc:
        raise _BuiltRequiresPythonError(pending, exc.spec, str(exc)) from exc


def _check_wheel_requires_python(
    name: str, version: str, wheel: Path, overrides: tuple[PackageOverride, ...]
) -> None:
    """Check host Python compatibility using wheel metadata and package overrides."""
    label = _chain_label(name, version)
    try:
        text = read_wheel_metadata(wheel)
    except (OSError, UnsupportedWheelError) as exc:
        msg = f"build requirement {label} has unreadable wheel metadata: {exc}"
        raise BuildEnvError(msg) from exc
    if text is None:
        msg = f"build requirement {label} has no readable wheel METADATA"
        raise BuildEnvError(msg)

    requires_python = message_from_string(text).get("Requires-Python")
    for package_override in overrides:
        if (
            package_override.name == canonicalize_name(name)
            and Version(version) in package_override.version_range
            and package_override.requires_python is not None
        ):
            requires_python = package_override.requires_python
            break

    if requires_python is None:
        return

    try:
        spec = SpecifierSet(requires_python)
        validate_specifier_versions(spec)
    except ValueError as exc:
        msg = (
            f"build requirement {label} has invalid Requires-Python"
            f" {requires_python!r}: {exc}"
        )
        raise BuildEnvError(msg) from exc

    host = ResolveTarget.for_host()
    if not host.admits_requires_python(spec):
        msg = (
            f"build requirement {label} requires Python {spec} but the"
            f" host is Python {host.python_full_version}"
        )
        raise _WheelRequiresPythonError(spec, msg)


def _chain_suffix(chain: BuildChain) -> str:
    """Render ``chain`` for an error message, or nothing when it is empty."""
    return f" (chain: {' -> '.join(chain)})" if chain else ""


def _wheel_barring_dist_policy(
    inputs: ResolveInputs, pin: IndexPin
) -> DistPolicy | None:
    """Return the ``dist-policy`` in force for ``pin`` when it bars wheels.

    ``None`` when neither a per-package nor a per-index override sets
    ``sdist-only`` or ``sdist-only``. Only those policies bar wheels
    here because the build env's own resolve runs at ``wheel-or-sdist``.
    Whether the index published a wheel to bar is
    not known here, so a returned policy says the env would have refused
    one, not that one existed.

    A per-package and a per-index override that both set the field are a
    conflict the resolve has already raised, so the per-package one is
    read first.
    """
    canonical = canonicalize_name(pin.name)
    version = Version(pin.version)

    policy = next(
        (
            package.dist_policy
            for package in inputs.package_overrides
            if package.dist_policy is not None
            and package.name == canonical
            and version in package.version_range
        ),
        None,
    )

    if policy is None:
        policy = _serving_index_dist_policy(inputs, pin.index)

    if policy is DistPolicy.SDIST_ONLY:
        return policy
    return None


def _serving_index_dist_policy(
    inputs: ResolveInputs, pin_index: str
) -> DistPolicy | None:
    """Return the ``dist-policy`` the index that served ``pin_index`` sets.

    An override is keyed by the configured index name, and a pin records
    its index URL with credentials stripped, so the match runs over
    stripped URLs.  Two indexes differing only in credentials are
    indistinguishable to a pin, so neither is read.
    """
    serving = [
        index for index in inputs.indexes if strip_userinfo(index.url) == pin_index
    ]
    if len(serving) != 1:
        return None

    override = inputs.index_overrides.get(serving[0].name)
    return override.dist_policy if override is not None else None


def _no_wheel_clause(inputs: ResolveInputs, pin: IndexPin, label: str) -> str:
    """Return a refusal clause for a build requirement with no admissible wheel."""
    barred_by = _wheel_barring_dist_policy(inputs, pin)
    if barred_by is None:
        return f"{label} has no admissible wheel for this build host"

    return (
        f"{label} has dist-policy '{barred_by.value}',"
        " which admits no wheel into the build env"
    )


if TYPE_CHECKING:

    @overload
    def _without_build_permission(override: PackageOverride) -> PackageOverride: ...

    @overload
    def _without_build_permission(override: IndexOverride) -> IndexOverride: ...


def _without_build_permission(
    override: PackageOverride | IndexOverride,
) -> PackageOverride | IndexOverride:
    """Return ``override`` with any build permission it grants removed.

    Build-requirement resolves must not start builds outside the depth budget.
    """
    if override.build_policy in (None, BuildPolicy.NEVER):
        return override
    return override.replace(build_policy=None)


def _promote_prepared_wheels(
    lock: LockInput, destination: BuildWheelCache, prepared: BuildWheelCache
) -> None:
    """Promote only bytes that match an artifact chosen by the ordinary solve."""
    for entry in iter_artifacts(lock):
        if entry.local_path is not None or not entry.filename.endswith(".whl"):
            continue

        data = prepared.get(entry.url, entry.hash_algo, entry.digest)
        if data is not None:
            destination.put(entry.url, data)


class _BuildRequirementInputs(ResolveInputs):
    """Tentative pins checked by _check_built_requires_python before installation."""

    __slots__ = ()
    defer_sdist_python_to_install = True


def _inner_resolve_inputs(
    inputs: ResolveInputs, *, dist_policy: DistPolicy
) -> ResolveInputs:
    """Return the settings the build-requires resolve runs under.

    Only the fields named here cross into it: build deps come from the
    configured indexes alone, so the outer run's own requirements and
    sources stay out.  The cutoff and the decision order cross because
    this resolve picks the backend that writes the metadata the outer
    resolve reads, and a lock reproduces only if this search does too.
    """
    return _BuildRequirementInputs(
        allow_zip_sdists=inputs.allow_zip_sdists,
        indexes=inputs.indexes,
        package_overrides=tuple(
            _without_build_permission(override) for override in inputs.package_overrides
        ),
        index_overrides={
            name: _without_build_permission(override)
            for name, override in inputs.index_overrides.items()
        },
        uploaded_prior_to=inputs.uploaded_prior_to,
        decision_order=inputs.decision_order,
        dist_policy=dist_policy,
        metadata_policy=inputs.metadata_policy,
        build_policy=BuildPolicy.NEVER,
    )


def needs_build_install(requires: list[str]) -> bool:
    """Whether bootstrap or hook requirements need the inner resolver."""
    if not requires:
        return False

    # An unconditional requirement makes checking the other markers unnecessary.
    if any(";" not in requirement for requirement in requires):
        return True

    environment = host_environment()
    return any(
        _requirement_applies(requirement, environment, keep_root_checks=True)
        for requirement in requires
    )


def _applicable_requirements(requires: list[str]) -> list[str]:
    """Return the entries of ``requires`` the host has to install.

    The venv is created from the host interpreter, so a requirement
    whose PEP 508 marker excludes the host is never installed.
    """
    environment = host_environment()
    return [
        requirement
        for requirement in requires
        if _requirement_applies(requirement, environment)
    ]


def _requirement_applies(
    requirement: str, environment: Mapping[str, str], *, keep_root_checks: bool = False
) -> bool:
    """Whether ``requirement`` applies under the ``environment`` marker values.

    An unparseable string and a marker nothing decides both count as
    applying, since neither shows the host to be excluded.
    """
    try:
        parsed = parse_requirement(requirement)
        if keep_root_checks:
            validate_specifier_versions(parsed.specifier)
    except ValueError:
        return True

    if parsed.marker is None:
        return True

    try:
        # Direct sources and extra/group markers have additional root diagnostics.
        if keep_root_checks and (
            parsed.url is not None
            or not variable_names(parsed.marker) <= environment.keys()
        ):
            return True

        return dependency_marker_holds(parsed.marker, environment)
    except (UnevaluableMarkerError, IntractableMarkerError):
        return True


def _render_synthetic_pyproject(requires: list[str]) -> str:
    """Render a tiny pyproject.toml whose deps are ``requires``.

    Used as input to the inner resolve; the on-disk file is
    discarded with the rest of the temp tree.  The dummy name and
    version make the inner resolver happy without depending on the
    outer project's name/version.
    """
    return toml_writer.dumps(
        {
            "project": {
                "name": "_nab_build_env",
                "version": "0.0.0",
                "dependencies": requires,
            }
        }
    )
