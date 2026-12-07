"""Prepare immutable build inputs while an earlier local backend runs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from packaging.utils import canonicalize_name

from nab_index.cache import BuildWheelCache, OnDiskCache
from nab_index.http.transport import raise_unless_ok
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_provider.errors import HttpError
from nab_provider.index.config import IndexConfig, SimpleSerialization
from nab_provider.pep508 import parse_requirement
from nab_provider.policy import BuildPolicy, DecisionOrder, MetadataPolicy
from nab_provider.requirements_file import InvalidProjectRequirementError

from ..inputs import ResolveInputs
from .errors import BuildBackendError
from .pyproject import build_system, read_build_pyproject, static_metadata_from_document

if TYPE_CHECKING:
    from collections.abc import Sequence

    from packaging.requirements import Requirement

    from nab_index.http.transport import HttpResponse
    from nab_provider.sources.model import LocalSource

    from ..lockfile.model import WheelArtifact

# Bound each of the two jobs to one listing, one sidecar, and one small wheel.
_MAX_PREPARED_SOURCES = 2
_MAX_METADATA_RESPONSE = 8 * 1024 * 1024
_MAX_PREPARED_WHEEL = 2 * 1024 * 1024


def _may_build(source: LocalSource, inputs: ResolveInputs) -> bool:
    """Check permission without needing the version a backend will report."""
    policies = [
        rule
        for rule in inputs.package_overrides
        if rule.name == source.name and rule.build_policy is not None
    ]
    if policies:
        if len(policies) != 1 or not (~policies[0].version_range).is_empty:
            return False

        policy = policies[0].build_policy
    else:
        policy = inputs.build_policy
    return policy in (BuildPolicy.BUILD_LOCAL, BuildPolicy.BUILD_REMOTE)


def plan_build_input_preparation(
    inputs: ResolveInputs, requirements: Sequence[Requirement], directory: Path
) -> BuildInputPreparation | None:
    """Find direct sources whose build permission does not depend on a version."""
    if len(inputs.indexes) != 1 or inputs.index_overrides:
        return None

    index = inputs.indexes[0]
    if urlsplit(index.url).scheme not in ("http", "https"):
        return None

    names = {
        canonicalize_name(requirement.name)
        for requirement in requirements
        if requirement.marker is None and requirement.url is None
    }
    paths = tuple(
        dict.fromkeys(
            Path(source.path)
            for source in inputs.local_sources
            if source.name in names
            and source.subdirectory is None
            and not source.cache_built_metadata
            and _may_build(source, inputs)
        )
    )
    if len(paths) <= 1:
        return None

    return BuildInputPreparation(paths, inputs, directory)


class BuildInputPreparation:
    """Own one cancellable worker and its private cache for this resolve."""

    def __init__(
        self, paths: tuple[Path, ...], inputs: ResolveInputs, directory: Path
    ) -> None:
        self.paths = paths
        self.inputs = inputs
        self.index = inputs.indexes[0]
        self.directory = directory
        self._started = False
        self._scratch: tempfile.TemporaryDirectory[str] | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._prepared: dict[tuple[str, ...], Path] = {}

    def cache_for(self, source: Path, requirements: tuple[str, ...]) -> Path | None:
        """Start at the first actual build and locate the cache for a later one."""
        if source not in self.paths or len(requirements) != 1:
            return None
        if not self._started:
            self._started = True
            self._start(source, requirements[0])
            return None

        path = self._prepared.get(requirements)
        if path is None:
            return None

        # Cache records are published atomically, including while the worker runs.
        return path / "cache"

    def _plans(self, source: Path, current: str) -> list[str]:
        cache = OnDiskCache(
            self.directory, self.index.url, serialization=self.index.serialization
        )
        overridden = {item.name for item in self.inputs.package_overrides}
        requirements: list[str] = []
        for path in self.paths:
            if path == source:
                continue

            try:
                data = read_build_pyproject(path)
                if static_metadata_from_document(data) is not None:
                    continue

                _, declared, _ = build_system(path, data)
                if (
                    len(declared) != 1
                    or declared[0] == current
                    or declared[0] in requirements
                ):
                    continue

                requirement = parse_requirement(declared[0])
            except (
                BuildBackendError,
                InvalidProjectRequirementError,
                ValueError,
            ):
                continue
            name = canonicalize_name(requirement.name)
            if (
                requirement.marker is not None
                or requirement.url is not None
                or name in overridden
            ):
                continue
            if cache.get_simple_policy(name) is not None:
                continue

            requirements.append(declared[0])
            # Limit the worker to two independent listing/sidecar pairs.
            if len(requirements) == _MAX_PREPARED_SOURCES:
                break
        return requirements

    def _start(self, source: Path, current: str) -> None:
        try:
            requirements = self._plans(source, current)
            if not requirements:
                return

            self._scratch = tempfile.TemporaryDirectory(
                prefix="nab-build-metadata-", ignore_cleanup_errors=True
            )
            root = Path(self._scratch.name)
            command = root / "command.json"
            cutoff = self.inputs.uploaded_prior_to
            command.write_text(
                json.dumps(
                    {
                        "index": self.index.url,
                        "serialization": self.index.serialization.value,
                        "metadata_policy": self.inputs.metadata_policy.value,
                        "decision_order": self.inputs.decision_order.value,
                        "cutoff": cutoff.isoformat() if cutoff is not None else None,
                        "requirements": requirements,
                    }
                ),
                encoding="utf-8",
            )

            # The caller's working directory must not shadow the installed worker.
            self._process = subprocess.Popen(  # noqa: S603 - this interpreter and an owned command file
                [sys.executable, "-m", "nab_project._build.preparation", str(command)],
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            self.close()
            return
        self._prepared = {
            (requirement,): root / str(number)
            for number, requirement in enumerate(requirements)
        }

    def close(self) -> None:
        """Stop unused network requests before releasing the private cache."""
        process = self._process
        try:
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
        finally:
            if self._scratch is not None:
                self._scratch.cleanup()


class _MetadataTransport:
    """Allow one listing and one sidecar for the single build requirement."""

    def __init__(self, listing: str) -> None:
        self._transport = Urllib3AsyncTransport()
        self._listing: str | None = listing
        self._allow_sidecar = True

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> HttpResponse:
        if url == self._listing:
            self._listing = None
        elif self._allow_sidecar and urlsplit(url).path.endswith(".metadata"):
            self._allow_sidecar = False
        else:
            msg = "Outside build metadata preparation budget"
            raise HttpError(msg)
        return await self._transport.get_bounded(
            url, _MAX_METADATA_RESPONSE, headers=headers
        )

    async def aclose(self) -> None:
        await self._transport.aclose()


async def _prepare_wheel(wheel: WheelArtifact, cache: BuildWheelCache) -> None:
    limit = wheel.size
    if limit is None or limit > _MAX_PREPARED_WHEEL:
        return

    transport = Urllib3AsyncTransport()
    try:
        response = await transport.get_bounded(wheel.url, limit)
        raise_unless_ok(response, wheel.url)
    finally:
        await transport.aclose()

    algorithm, digest = wheel.primary_digest
    body = response.content
    if hashlib.new(algorithm, body).hexdigest() == digest:
        cache.put(wheel.url, body)


def _prepare_metadata(requirement: str, inputs: ResolveInputs, directory: Path) -> None:
    # The nested resolver can start a preparation worker itself.
    from .env.requirements import BuildRequirements

    name = canonicalize_name(parse_requirement(requirement).name)
    listing = inputs.indexes[0].url.rstrip("/") + f"/{name}/"
    directory.mkdir()
    # A verified sidecar is still useful if subsequent demand exceeded the budget.
    with suppress(Exception):
        selected = BuildRequirements.prepare_requirement_metadata(
            requirement, inputs, directory, partial(_MetadataTransport, listing)
        )
        if selected is not None:
            asyncio.run(_prepare_wheel(selected, BuildWheelCache(directory / "cache")))


def _main(command: Path) -> None:
    data = json.loads(command.read_text(encoding="utf-8"))
    inputs = ResolveInputs(
        indexes=(
            IndexConfig(
                "prepared", data["index"], SimpleSerialization(data["serialization"])
            ),
        ),
        metadata_policy=MetadataPolicy(data["metadata_policy"]),
        decision_order=DecisionOrder(data["decision_order"]),
        uploaded_prior_to=datetime.fromisoformat(data["cutoff"])
        if data["cutoff"] is not None
        else None,
    )
    with ThreadPoolExecutor(max_workers=len(data["requirements"])) as pool:
        for number, requirement in enumerate(data["requirements"]):
            pool.submit(
                _prepare_metadata, requirement, inputs, command.parent / str(number)
            )


if __name__ == "__main__":
    _main(Path(sys.argv[1]))
