"""Observe real proxy resolution over model-generated index metadata."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING
from unittest.mock import patch

from packaging.requirements import Requirement
from packaging.version import Version

from nab_candidates import release_search
from nab_candidates.file_search import FileMetadataKey, FileSearchKey, YankAdmissionKey
from nab_project._compat import override
from nab_provider.errors import YankAdmissionRequiredError
from nab_provider.index.files import SdistFile, WheelFile
from nab_provider.policy import ExtrasMode
from nab_provider.provider import Provider
from nab_provider.requirements.inputs import ProxyConstraints, build_resolver_inputs
from nab_provider.sources.vcs_admission import VcsConfig
from nab_provider.targets.markers import dependency_marker_holds
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_metadata, make_wheel
from nab_provider.yanked.catalogue import Candidate
from nab_provider.yanked.files import mark_yanked
from nab_provider.yanked.search import YankSearchProvider
from nab_resolver.errors import ResolutionError, ResolutionTerminatedError
from nab_resolver.resolver import Resolver
from nab_resolver.types import Incompatibility
from nab_test_support.coordinator import make_coordinator

from .yanking_model import Artifact, Case, Key, Node, Solution, live_completions

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from nab_candidates.admission import AdmissionScope
    from nab_provider.yanked.catalogue import CandidateMetadata
    from nab_resolver.types import RangeProtocol, RootRequirement

# The release trial uses the selected version as part of an extra's metadata key.
ReleaseKey = str | tuple[str, Version]
if TYPE_CHECKING:
    ReleaseRanges = Mapping[ReleaseKey, RangeProtocol[Version]]
    FileClause = Incompatibility[FileSearchKey, int]

TARGETS = {
    "linux": ResolveTarget.for_declared(
        python_version="3.11", spec=PlatformSpec("linux_x86_64")
    ),
    "win32": ResolveTarget.for_declared(
        python_version="3.11", spec=PlatformSpec("windows_amd64")
    ),
}


def node_for(package: str) -> Node:
    name, _, extra = package.partition("[")
    return Node(name, bool(extra))


class Observation:
    """One actual preparation call and the independently knowable state before it."""

    def __init__(
        self,
        search: YankSearchProvider,
        candidate: Candidate,
        artifacts: dict[Key, Artifact],
        *,
        live_trial: bool,
    ) -> None:
        self.live_trial = live_trial
        # Metadata requests have a single solver value, zero.
        self.metadata_requested = any(
            isinstance(package, FileMetadataKey)
            and search.tokens.files[package.candidate] == candidate
            and 0 in allowed
            for package, allowed in search.positive.items()
        )
        self.inherited = search.scope.live
        self.target = node_for(candidate.package)
        self.artifact = artifacts[candidate.base, candidate.label, candidate.yanked]
        self.selected = {
            node_for(name): artifacts[item.base, item.label, item.yanked]
            for name, token in search.decisions.items()
            if isinstance(name, str)
            for item in (search.tokens.files[token],)
        }
        self.available = frozenset(
            node_for(name)
            for name, token in search.decisions.items()
            if isinstance(name, str)
            and search.catalogue.facts.get(search.tokens.files[token]) is not None
        )


class Harness:
    """Use real providers and inspect calls without replacing their decisions."""

    def __init__(
        self, case: Case, *, unavailable: frozenset[Key] = frozenset()
    ) -> None:
        self.case = case
        self.artifacts = {item.key: item for item in case.artifacts}
        self.by_url = {item.url: item for item in case.artifacts}

        listings: dict[str, list[WheelFile | SdistFile]] = {}
        metadata: dict[str, str] = {}
        for artifact in case.artifacts:
            wheel = make_wheel(
                artifact.version, package=artifact.name, url=artifact.url
            )
            file = mark_yanked(wheel, reason="withdrawn") if artifact.yanked else wheel
            listings.setdefault(artifact.name, []).append(file)
            metadata[artifact.url + ".metadata"] = (
                make_metadata(
                    artifact.name,
                    artifact.version,
                    *(req.text for req in artifact.dependencies),
                    metadata_version="2.2",
                    provides_extra=("x",),
                )
                + "\n"
            )

        listings.setdefault("missing", [])
        self.port = make_coordinator(listings=listings, metadata_by_url=metadata)
        for key in unavailable:
            artifact = self.artifacts[key]
            url = artifact.url + ".metadata"
            self.port.index.record_offline_metadata_miss(
                artifact.name, artifact.version, url
            )
            self.port.index.store_metadata(
                artifact.name, artifact.version, None, metadata_url=url
            )

        target = TARGETS[case.platform]
        roots = [Requirement(r.text) for r in case.roots]
        constraints = [Requirement(r.text) for r in case.constraints]
        prepared = build_resolver_inputs(
            roots,
            VcsConfig(),
            environment=target.marker_env,
            marker_holds=dependency_marker_holds,
        )
        bounded = build_resolver_inputs(
            constraints,
            VcsConfig(),
            environment=target.marker_env,
            marker_holds=dependency_marker_holds,
            kind="constraint",
        )
        constraint_ranges = ProxyConstraints(bounded.ranges)
        active = {root.origin for root in (*prepared.roots, *bounded.roots)}
        declarations = [r for r in (*roots, *constraints) if str(r) in active]
        factory = partial(
            Provider,
            self.port,
            target=target,
            root_requirements=prepared.ranges,
            constraints=constraint_ranges,
            extras_mode=ExtrasMode.BACKTRACK,
            defer_yanked=True,
        )
        self.search = YankSearchProvider.from_requirements(
            factory(),
            factory,
            prepared.roots,
            declarations,
            constraint_ranges,
            preferences={},
        )
        self.original_prepare: Callable[[Candidate], CandidateMetadata | None] = (
            self.search.catalogue.prepare
        )
        self.original_clauses = YankSearchProvider.consume_pending_clauses
        self.original_new_query = self.search.new_query
        self.current_query = self.search, False
        self.observations: list[Observation] = []
        self.clauses: list[tuple[AdmissionScope[Candidate], FileClause]] = []
        self.error: ResolutionError | None = None

    def prepare(self, candidate: Candidate) -> CandidateMetadata | None:
        query, live_trial = self.current_query
        self.observations.append(
            Observation(query, candidate, self.artifacts, live_trial=live_trial)
        )
        return self.original_prepare(candidate)

    def new_query(
        self, scope: AdmissionScope[Candidate], *, live_trial: bool = False
    ) -> YankSearchProvider:
        """Observe the actual query that owns each preparation and conflict."""
        query = self.original_new_query(scope, live_trial=live_trial)
        self.current_query = query, live_trial
        return query

    def resolve(self, *, admission_only: bool = False) -> Solution | None:
        """Check file identities separately from the release-only trial."""

        def observe_clauses(query: YankSearchProvider) -> list[FileClause]:
            clauses = self.original_clauses(query)
            self.clauses.extend((query.scope, clause) for clause in clauses)
            return clauses

        # Limit the extra checks to the release trial. File searches use integer tokens.
        harness = self

        class ObservedReleaseResolver(Resolver[ReleaseKey, Version]):
            @override
            def resolve(
                self,
                requirements: ReleaseRanges
                | Sequence[RootRequirement[ReleaseKey, Version]],
                constraints: ReleaseRanges | None = None,
            ) -> dict[ReleaseKey, Version]:
                def prepare_live(candidate: Candidate) -> CandidateMetadata | None:
                    allowed = self.solution.get(candidate.package)
                    assert allowed is not None
                    assert candidate.version in allowed
                    assert not candidate.yanked
                    return harness.original_prepare(candidate)

                with patch.object(harness.search.catalogue, "prepare", prepare_live):
                    return super().resolve(requirements, constraints)

        with (
            patch.object(release_search, "Resolver", ObservedReleaseResolver),
            patch.object(self.search.catalogue, "prepare", self.prepare),
            patch.object(self.search, "new_query", self.new_query),
            patch.object(
                YankSearchProvider, "consume_pending_clauses", observe_clauses
            ),
        ):
            try:
                if admission_only:
                    selected = self.search.admission.run(self.search.run_query)
                    pins, provider = self.search.admission.adopt(selected)
                else:
                    # Supply a withdrawal only for a package requested by these roots.
                    withdrawal = next(
                        (
                            YankAdmissionRequiredError(
                                artifact.name, Version(artifact.version)
                            )
                            for artifact in self.artifacts.values()
                            if artifact.yanked and artifact.name in self.search.roots
                        ),
                        None,
                    )
                    pins, provider = self.search.resolve(withdrawal=withdrawal)
            except ResolutionTerminatedError:
                raise
            except ResolutionError as exc:
                self.error = exc
                return None

        selected = set()
        for name, version in pins.items():
            if "[" in name:
                continue
            files = provider.dist_files_for(name, version)
            assert len(files) == 1, (name, files)
            selected.add(self.by_url[files[0].url].key)
        return Solution(frozenset(selected), frozenset(node_for(name) for name in pins))

    def check_preparations(self, valid: frozenset[Solution]) -> None:
        """Validate permission and live alternatives using only the graph model."""
        for observation in self.observations:
            if observation.live_trial:
                # Backtracking can demand metadata before a new package decision.
                # This first query may only read files that have not been yanked.
                assert not observation.artifact.yanked, observation
                assert observation.metadata_requested, observation
                continue

            selection = {
                node.name: artifact for node, artifact in observation.selected.items()
            }
            permitted = self.case.reachable(
                selection, frozenset(observation.selected), observation.available
            )
            assert observation.target in permitted, observation
            if not observation.artifact.yanked:
                continue
            assert not live_completions(
                self.case,
                valid,
                observation.selected,
                observation.available,
                observation.artifact.name,
                observation.inherited,
            ), (
                "scoped live solution still possible",
                observation.selected,
                observation.artifact,
            )

    def check_clauses(self, valid: frozenset[Solution]) -> None:
        """A conditional incompatibility must preserve valid graphs in its scope."""
        for scope, clause in self.clauses:
            assumed = {
                node_for(candidate.package): self.artifacts[
                    candidate.base, candidate.label, candidate.yanked
                ]
                for candidate in scope.fixed
            }
            scoped = frozenset(
                solution
                for solution in valid
                if all(
                    node not in solution.nodes or artifact.key in solution.files
                    for node, artifact in assumed.items()
                )
                and not any(
                    name in scope.live and yanked for name, _, yanked in solution.files
                )
            )
            fixed: dict[Node, Artifact] = {}
            contradictory = False
            for term in clause.terms:
                assert term.is_positive()
                package = term.package
                if isinstance(package, (FileMetadataKey, YankAdmissionKey)):
                    candidates = (self.search.tokens.files[package.candidate],)
                else:
                    candidates = tuple(
                        item
                        for token, item in self.search.tokens.files.items()
                        if item.package == package and token in term.constraint
                    )
                assert len(candidates) == 1
                candidate = candidates[0]
                node = node_for(candidate.package)
                artifact = self.artifacts[
                    candidate.base, candidate.label, candidate.yanked
                ]
                if node in fixed and fixed[node] != artifact:
                    contradictory = True
                fixed[node] = artifact
            assert contradictory or not any(
                solution.extends(fixed) for solution in scoped
            ), (scope, clause, fixed, scoped)
