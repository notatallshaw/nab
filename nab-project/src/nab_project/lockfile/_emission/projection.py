"""Project resolved pins into checked lock rows across install contexts."""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "nab_markersets.conversions",
    "nab_markersets.errors",
    "nab_markersets.markersets",
    "nab_project.conflicts",
    "nab_project.lockfile._emission.artifacts",
    "nab_project.lockfile._emission.forks",
    "nab_project.lockfile._emission.markers",
    "nab_project.lockfile.coverage",
    "nab_project.lockfile.disjointness",
    "nab_project.lockfile.errors",
    "nab_project.lockfile.groups",
    "nab_project.lockfile.model",
    "nab_provider.conflict_kind",
    "nab_provider.targets.tags",
    "packaging.specifiers",
    "packaging.utils",
    "packaging.version",
    "pathlib",
)

from collections import Counter, defaultdict
from functools import cached_property, reduce
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_candidates.records import Record
from nab_markersets.conversions import PreparedMarkerSets
from nab_markersets.errors import IntractableMarkerSet
from nab_markersets.markersets import DecisionStore, MarkerSet
from nab_provider.conflict_kind import KIND_GROUP
from nab_provider.targets.tags import TagSet, wheel_tag_set
from nab_provider.value import replace

from ...conflicts import conflict_exclusion_groups, conflict_member_groups
from ..coverage import validate_marker_coverage
from ..disjointness import validate_marker_disjointness
from ..errors import DivergentBaseDependencyError, LockValidationError
from ..groups import BASE_MEMBER
from ..model import ArchivePin, IndexPin, LocalPin, VcsPin
from .artifacts import wheel_sort_key
from .forks import (
    ForkAxes,
    build_marker,
    fork_index,
    fork_projections,
    forked_exclusion_groups,
    target_signatures,
)
from .markers import (
    finalize_parts,
    pinned_env_rows,
    prepare_environment_rows,
    selection_marker,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from collections.abc import Set as AbstractSet
    from typing import Protocol, TypeVar

    from packaging.markers import Marker
    from packaging.tags import Tag

    from nab_provider.targets.model import ResolveTarget

    from ..disjointness import PackageIdentity
    from ..model import LockInput, PinShape, SdistArtifact, TargetLock, WheelArtifact
    from .forks import PinGroup

    _CovariantLockedPackage = TypeVar(  # noqa: PLC0105 - spell out covariance.
        "_CovariantLockedPackage", bound=PackageIdentity, covariant=True
    )

    class _PackageOutput(Protocol[_CovariantLockedPackage]):
        """Construct a package retaining the builder's owned dependency list."""

        def __call__(
            self,
            pin: PinShape,
            marker: Marker | None = None,
            *,
            lock_dir: Path,
            _labels: Sequence[str] = (),
            dependencies: list[dict[str, str]] | None = None,
        ) -> _CovariantLockedPackage: ...


class _PendingDependencies(Record):
    """An owned dependency list completed before the package leaves the builder."""

    __slots__ = __match_args__ = ("name", "labels", "entries")
    name: str
    labels: Sequence[str]
    entries: list[dict[str, str]]

    def __init__(
        self, *, name: str, labels: Sequence[str], entries: list[dict[str, str]]
    ) -> None:
        self.name = name
        self.labels = labels
        self.entries = entries


def project_rows(
    lock_input: LockInput,
    *,
    lock_dir: Path | None,
    package_output: _PackageOutput[_CovariantLockedPackage],
) -> list[_CovariantLockedPackage]:
    """Validate package selections and project their rows for one lock writer."""
    lock_input = _name_base_group(lock_input)

    base = (lock_dir if lock_dir is not None else Path.cwd()).resolve()
    exclusion_groups = conflict_exclusion_groups(lock_input.conflicts)
    store = DecisionStore()

    # The marker universe and coverage check share the same converted rows.
    environment_rows, uses_implementation_version = prepare_environment_rows(
        lock_input.environments
    )

    universe, env_rows = _emission_scope(lock_input, store, rows=environment_rows)
    prepared_sets = PreparedMarkerSets()
    package_records = _build_packages(
        lock_input,
        base,
        exclusion_groups,
        universe,
        env_rows,
        store,
        prepared_sets=prepared_sets,
        package_output=package_output,
    )
    package_records.sort(key=_package_sort_key)

    validate_marker_disjointness(
        package_records,
        environments=lock_input.marker_envs,
        extras=lock_input.extras,
        groups=lock_input.active_groups,
        exclusive_groups=exclusion_groups,
        declared_groups=conflict_member_groups(lock_input.conflicts),
        prepared_sets=prepared_sets,
    )

    validate_marker_coverage(
        [lock.target for lock in lock_input.targets.values()],
        environments=lock_input.environments,
        requested_targets=lock_input.requested_targets,
        store=store,
        environment_sets=environment_rows,
        uses_implementation_version=uses_implementation_version,
    )

    return package_records


def _installation_context(target: ResolveTarget) -> tuple[object, ...]:
    """Return the environment and selection a package-row marker can distinguish."""
    return (
        tuple(sorted(target.marker_env.items())),
        target.micro_clauses,
        target.selection,
    )


def _check_build_variants(targets: Mapping[str, TargetLock]) -> None:
    """Reject build-specific selections that PEP 508 cannot distinguish."""
    by_context: dict[tuple[object, ...], TargetLock] = {}
    for lock in targets.values():
        target = lock.target
        spec = target.platform_spec
        if spec is None:
            continue

        key = _installation_context(target)
        previous = by_context.get(key)
        if previous is not None and previous.target.platform_spec != spec:
            changed = set(previous.pins) ^ set(lock.pins)
            changed.update(
                name
                for name in previous.pins.keys() & lock.pins.keys()
                if frozenset(previous.package_gates.get(name, ()))
                != frozenset(lock.package_gates.get(name, ()))
            )
            if changed:
                message = (
                    f"{previous.target.label} and {target.label} have different"
                    f" package selections ({', '.join(sorted(changed))});"
                    " lock these builds separately"
                )
                raise LockValidationError(message)
        by_context[key] = lock


def _name_base_group(lock_input: LockInput) -> LockInput:
    """Apply the configured base group to package membership conditions.

    The builder records :data:`~nab_project.lockfile.groups.BASE_MEMBER` on every
    package the project's own dependencies reach.  With ``base-group``
    unset, those packages lose that condition and stay unconditional.
    """
    name = lock_input.base_group
    # An unnamed base is removed below, so nothing is renamed.
    member = BASE_MEMBER if name is None else (KIND_GROUP, name)
    targets = {
        label: replace(
            lock,
            package_gates={
                gated: tuple(
                    member if gate_member == BASE_MEMBER else gate_member
                    for gate_member in gate
                )
                for gated, gate in lock.package_gates.items()
                if name is not None or BASE_MEMBER not in gate
            },
        )
        for label, lock in lock_input.targets.items()
    }
    return replace(lock_input, targets=targets)


def _dependency_reference(
    package: PackageIdentity,
    names: Mapping[str, int],
    versions: Mapping[tuple[str, str | None], int],
) -> dict[str, str]:
    """Use only emitted identity fields needed to distinguish the child row."""
    name = str(package.name)
    reference = {"name": name}
    if names[name] == 1:
        return reference

    version = str(package.version) if package.version is not None else None
    if version is not None and versions[name, version] == 1:
        reference["version"] = version
        return reference
    reference["marker"] = str(package.marker)
    return reference


def _complete_dependency_references(
    packages: Sequence[PackageIdentity],
    rows: Mapping[tuple[str, str], int],
    pending: Sequence[_PendingDependencies],
    targets: Mapping[str, TargetLock],
) -> None:
    """Resolve forward references after every child row has its final identity."""
    if not pending:
        return

    names = Counter(str(package.name) for package in packages)
    versions = Counter(
        (
            str(package.name),
            str(package.version) if package.version is not None else None,
        )
        for package in packages
    )
    for parent in pending:
        children: set[int] = set()
        for label in parent.labels:
            for child in targets[label].dependencies.get(parent.name, ()):
                index = rows.get((canonicalize_name(child), label))
                if index is None:
                    message = (
                        f"{parent.name} depends on missing package {child} in {label}"
                    )
                    raise LockValidationError(message)
                children.add(index)
        references = [
            _dependency_reference(packages[index], names, versions)
            for index in children
        ]
        references.sort(
            key=lambda item: (
                item["name"],
                item.get("version", ""),
                item.get("marker", ""),
            )
        )
        parent.entries[:] = references


def _emission_scope(
    lock_input: LockInput,
    store: DecisionStore | None = None,
    rows: Sequence[MarkerSet] | None = None,
) -> tuple[MarkerSet, tuple[Mapping[str, str], ...] | None]:
    """Return the declared environment universe and its pinned values.

    Package markers may simplify within the union of the declared rows. Use
    the full universe when no rows are declared or all are empty. Treat an
    undecidable row as inhabited. The point table is available for a union
    with pinned values.
    """
    if not lock_input.environments:
        return MarkerSet.full(), None
    if rows is None:
        rows = [MarkerSet.from_marker(m) for m in lock_input.environments]
    try:
        uninhabited = all(row.is_empty(store=store) for row in rows)
    except IntractableMarkerSet:
        uninhabited = False
    if uninhabited:
        return MarkerSet.full(), None
    return (
        reduce(MarkerSet.union, rows, MarkerSet.empty()),
        pinned_env_rows(lock_input.environments),
    )


def _build_packages(
    lock_input: LockInput,
    lock_dir: Path,
    exclusion_groups: Sequence[AbstractSet[tuple[str, str]]],
    universe: MarkerSet,
    env_rows: tuple[Mapping[str, str], ...] | None,
    store: DecisionStore,
    *,
    prepared_sets: PreparedMarkerSets | None = None,
    package_output: _PackageOutput[_CovariantLockedPackage],
) -> list[_CovariantLockedPackage]:
    """Group pins by version and source and attach install conditions.

    Share compatible artifacts across the selected targets. A base dependency
    shared by every fork of an environment installs with no conflict member
    selected. Include transitive base dependencies and reject base pins that
    disagree across forks.
    """
    out: list[_CovariantLockedPackage] = []
    package_rows: dict[tuple[str, str], int] = {}
    pending_dependencies: list[_PendingDependencies] = []
    targets = lock_input.targets
    _check_build_variants(targets)
    by_name = _group_by_name(targets)
    env_signatures = target_signatures(targets)
    env_fork_counts = _count(env_signatures.values())
    base_names = _close_base_names(
        targets, env_signatures, env_fork_counts, lock_input.env_base_names
    )

    wheel_targets = _WheelTargets(targets)
    pin_groups = {}
    for canonical_name in tuple(by_name):
        groups = _group_pins(by_name[canonical_name], wheel_targets)
        pin_groups[canonical_name] = groups
        # A single group covers every target that contributed this package.
        if len(groups) == 1:
            del by_name[canonical_name]

    shortened: dict[str, Marker | None] = {}
    forked_groups = forked_exclusion_groups(exclusion_groups, targets)
    axes = ForkAxes(
        exclusion_groups=forked_groups,
        forks=fork_index(targets, env_signatures),
        targets=targets,
        env_signatures=env_signatures,
        # One selection marker per label; it does not vary by package.
        markers={
            label: selection_marker(lock.target, forked_groups)
            for label, lock in targets.items()
        },
        gates={
            (name, label): frozenset(gate)
            for label, lock in targets.items()
            for name, gate in lock.package_gates.items()
        },
        env_rows=env_rows,
        target_environments=lock_input.target_environments,
    )

    projections = fork_projections(axes, pin_groups, env_fork_counts, base_names)

    for canonical_name, groups in pin_groups.items():
        if canonical_name in by_name:
            _check_base_fork_agreement(
                canonical_name,
                by_name[canonical_name],
                groups,
                env_signatures,
                env_fork_counts,
                base_names,
            )

        for pin, labels in groups:
            parts = build_marker(
                canonical_name,
                labels,
                env_fork_counts,
                base_names,
                axes,
                projections,
            )
            marker = finalize_parts(
                parts,
                universe,
                canonical_name,
                shortened,
                store,
                prepared_sets=prepared_sets if len(groups) > 1 else None,
            )

            dependencies: list[dict[str, str]] | None = (
                []
                if any(
                    targets[label].dependencies.get(canonical_name) for label in labels
                )
                else None
            )
            for label in labels:
                package_rows[canonical_name, label] = len(out)
            if dependencies is not None:
                pending_dependencies.append(
                    _PendingDependencies(
                        name=canonical_name, labels=labels, entries=dependencies
                    )
                )
            out.append(
                package_output(
                    pin,
                    marker,
                    lock_dir=lock_dir,
                    _labels=labels,
                    dependencies=dependencies,
                )
            )

    _complete_dependency_references(out, package_rows, pending_dependencies, targets)

    return out


def _group_by_name(
    targets: Mapping[str, TargetLock],
) -> dict[str, dict[str, PinShape]]:
    """Pivot ``{label: TargetLock}`` to ``{canonical name: {label: pin}}``."""
    out: defaultdict[str, dict[str, PinShape]] = defaultdict(dict)
    for label, lock in targets.items():
        for raw_name, pin in lock.pins.items():
            out[canonicalize_name(raw_name)][label] = pin
    return out


class _WheelTargets:
    """Cache the targets accepting each wheel tag group during one lock emission."""

    def __init__(self, targets: Mapping[str, TargetLock]) -> None:
        self.targets = targets
        self._eligible: dict[frozenset[Tag], int] = {}

    @cached_property
    def positions(self) -> dict[str, int]:
        """Assign a target position only when wheel inventories differ."""
        return {label: i for i, label in enumerate(self.targets)}

    def eligible(self, filename: str) -> int:
        """Return the targets where the installer's tags could accept the wheel."""
        group = wheel_tag_set(filename) or frozenset()
        mask = self._eligible.get(group)
        if mask is None:
            mask = 0
            for i, lock in enumerate(self.targets.values()):
                target = lock.target
                # The installer need not use a provider's custom filename filter.
                if (
                    not target.tags_faithful
                    or type(target.tags) is not TagSet
                    or target.tags.accepts_tags(group)
                ):
                    mask |= 1 << i
            self._eligible[group] = mask
        return mask


def _group_pins(
    per_target: dict[str, PinShape], wheel_targets: _WheelTargets
) -> list[PinGroup]:
    """Return one pin and its sorted target labels for each lock row."""
    labels_by_key: defaultdict[tuple[object, ...], list[str]] = defaultdict(list)
    index_pins: defaultdict[tuple[object, ...], dict[str, IndexPin]] = defaultdict(dict)
    for label in sorted(per_target):
        pin = per_target[label]
        key = _pin_discriminator(pin)
        if isinstance(pin, IndexPin):
            index_pins[key][label] = pin
        labels_by_key[key].append(label)

    groups = []
    for key, labels in labels_by_key.items():
        pins = index_pins.get(key)
        if pins is None:
            groups.append((per_target[labels[0]], labels))
        else:
            groups.extend(_group_index_artifacts(pins, wheel_targets))
    return groups


def _group_index_artifacts(
    pins: Mapping[str, IndexPin], wheel_targets: _WheelTargets
) -> list[PinGroup]:
    """Keep one source archive per row while preserving the target wheel sets."""
    source = next((pin.sdist for pin in pins.values() if pin.sdist is not None), None)
    if all(
        pin.sdist is None or pin.sdist is source or pin.sdist == source
        for pin in pins.values()
    ):
        return _group_index_wheels(pins, wheel_targets)

    by_sdist: defaultdict[SdistArtifact | None, dict[str, IndexPin]] = defaultdict(dict)
    for label, pin in pins.items():
        by_sdist[pin.sdist][label] = pin
    return [
        group
        for subset in by_sdist.values()
        for group in _group_index_wheels(subset, wheel_targets)
    ]


def _group_index_wheels(
    pins: Mapping[str, IndexPin], wheel_targets: _WheelTargets
) -> list[PinGroup]:
    """Merge wheel inventories only when a shared row preserves their admission."""
    first = next(iter(pins.values())).wheels
    if all(pin.wheels == first for pin in pins.values()):
        wheels = {wheel.filename: wheel for wheel in reversed(first)}
        return [(_merge_index_pins(pins.values(), wheels.values()), list(pins))]

    wheels = {}
    offered: dict[str, int] = {}
    target_mask = 0
    conflicts: set[str] = set()
    for label, pin in pins.items():
        bit = 1 << wheel_targets.positions[label]
        target_mask |= bit
        for wheel in pin.wheels:
            filename = wheel.filename
            offered[filename] = offered.get(filename, 0) | bit
            previous = wheels.setdefault(filename, wheel)
            if previous is not wheel and previous != wheel:
                conflicts.add(filename)

    # A compatible wheel missing from a target must stay out of its lock row.
    for filename, present in offered.items():
        missing = target_mask & ~present
        if missing and missing & wheel_targets.eligible(filename):
            conflicts.add(filename)

    if not conflicts:
        return [(_merge_index_pins(pins.values(), wheels.values()), list(pins))]

    # Keep the first location when one target lists a filename more than once.
    inventories = {
        label: {wheel.filename: wheel for wheel in reversed(pin.wheels)}
        for label, pin in pins.items()
    }
    groups = _wheel_choice_groups(sorted(conflicts), inventories, wheel_targets)
    result: list[PinGroup] = []
    for labels in groups:
        files = {
            name: wheel
            for label in reversed(labels)
            for name, wheel in inventories[label].items()
        }
        pin = _merge_index_pins((pins[label] for label in labels), files.values())
        result.append((pin, labels))
    return result


def _wheel_choice_groups(
    conflicts: Sequence[str],
    inventories: Mapping[str, dict[str, WheelArtifact]],
    wheel_targets: _WheelTargets,
) -> list[list[str]]:
    """Keep builds with identical installation markers together for tag selection."""
    contexts: defaultdict[tuple[object, ...], list[str]] = defaultdict(list)
    for label in inventories:
        target = wheel_targets.targets[label].target
        contexts[_installation_context(target)].append(label)

    groups: list[tuple[dict[str, WheelArtifact | None], list[str]]] = []
    for members in contexts.values():
        choices = _context_wheels(conflicts, members, inventories, wheel_targets)
        for existing, labels in groups:
            if all(
                existing.get(name, wheel) == wheel for name, wheel in choices.items()
            ):
                existing.update(choices)
                labels.extend(members)
                break
        else:
            groups.append((choices, members))
    return [sorted(labels) for _, labels in groups]


def _context_wheels(
    conflicts: Sequence[str],
    members: Sequence[str],
    inventories: Mapping[str, dict[str, WheelArtifact]],
    wheel_targets: _WheelTargets,
) -> dict[str, WheelArtifact | None]:
    """Record the files or exclusions needed by the builds of one marker context."""
    choices: dict[str, WheelArtifact | None] = {}
    for label in members:
        bit = 1 << wheel_targets.positions[label]
        for name in conflicts:
            wheel = inventories[label].get(name)
            if wheel is None and not (wheel_targets.eligible(name) & bit):
                continue

            previous = choices.setdefault(name, wheel)
            if previous != wheel:
                msg = (
                    f"targets {', '.join(members)} have the same installation markers"
                    f" but disagree on {name}. Lock these builds separately."
                )
                raise LockValidationError(msg)
    return choices


def _pin_discriminator(pin: PinShape) -> tuple[object, ...]:
    """Return a hashable key that identifies the source + version of ``pin``."""
    if isinstance(pin, IndexPin):
        return ("index", pin.version, pin.index)
    if isinstance(pin, LocalPin):
        # editable and subdirectory change install behaviour, so two
        # otherwise-identical local pins differing only here are distinct.
        return (
            "local",
            pin.version,
            pin.path,
            pin.editable,
            pin.subdirectory or "",
        )
    if isinstance(pin, VcsPin):
        # requested_revision is informational; it does not affect the
        # checkout, so it is intentionally left out of the discriminator.
        return (
            "vcs",
            pin.vcs_type,
            pin.commit_id,
            pin.repo_url,
            pin.subdirectory or "",
        )
    if isinstance(pin, ArchivePin):
        return ("archive", pin.version, pin.url, pin.hashes, pin.subdirectory or "")
    msg = f"unknown pin shape: {pin!r}"
    raise TypeError(msg)


def _merge_index_pins(
    pins: Iterable[IndexPin], wheels: Iterable[WheelArtifact]
) -> IndexPin:
    """Build the index row and keep Requires-Python only when its targets agree."""
    remaining = iter(pins)
    head = next(remaining)
    sdist = head.sdist
    requires_python = head.requires_python
    for pin in remaining:
        if sdist is None:
            sdist = pin.sdist
        if pin.requires_python != requires_python:
            requires_python = None

    return IndexPin(
        name=head.name,
        version=head.version,
        index=head.index,
        sdist=sdist,
        wheels=tuple(sorted(wheels, key=wheel_sort_key)),
        requires_python=requires_python,
    )


def _close_base_names(
    targets: Mapping[str, TargetLock],
    env_signatures: Mapping[str, tuple[tuple[str, str], ...]],
    env_fork_counts: Mapping[tuple[tuple[str, str], ...], int],
    env_base_names: Mapping[tuple[tuple[str, str], ...], frozenset[str]],
) -> dict[tuple[tuple[str, str], ...], frozenset[str]]:
    """Close each env's base-name set under the emitted dependency edges.

    ``env_base_names`` records the names an independent base pass
    resolved, at that pass's versions, which emission discards in favour
    of the conflict-fork versions.  When the forks pin a base dependency
    lower than the base pass did, its emitted transitive closure differs:
    a package the forks pull in through the base dep is missing from
    ``env_base_names`` and would keep its membership clause, so it drops
    out of the no-member install context even though the base dep that
    requires it installs there.  Following the base (unconditional) edges
    present in every fork of the environment restores the closure, keeping
    the no-member context closed under the lock's own dependency graph.

    Preserves the missing-signature contract: only signatures present in
    ``env_base_names`` appear in the result, so an env with no base pass
    stays absent and its base status stays unknowable.
    """
    if not env_base_names:
        return dict(env_base_names)

    shared = _shared_fork_edges(targets, env_signatures, env_fork_counts)
    closed: dict[tuple[tuple[str, str], ...], frozenset[str]] = {}
    for signature, base in env_base_names.items():
        adjacency = shared.get(signature, {})
        reachable = set(base)
        stack = list(base)
        while stack:
            for dep in adjacency.get(stack.pop(), ()):
                if dep not in reachable:
                    reachable.add(dep)
                    stack.append(dep)
        closed[signature] = frozenset(reachable)
    return closed


def _shared_fork_edges(
    targets: Mapping[str, TargetLock],
    env_signatures: Mapping[str, tuple[tuple[str, str], ...]],
    env_fork_counts: Mapping[tuple[tuple[str, str], ...], int],
) -> dict[tuple[tuple[str, str], ...], dict[str, list[str]]]:
    """Per-env adjacency of the base edges present in every fork of the env.

    Walks ``base_dependencies`` (a package's unconditional edges), never
    the extra-folded ``dependencies``, so a dep a conflict member pulls in
    through an extra is not an edge here even when every fork activates
    that extra.  A base edge only some forks carry (a base dep pinned to a
    version whose deps differ) is dropped too.  Following these edges thus
    never promotes a member-only dep to base.
    """
    edge_counts: defaultdict[tuple[tuple[str, str], ...], Counter[tuple[str, str]]] = (
        defaultdict(Counter)
    )
    for label, lock in targets.items():
        counter = edge_counts[env_signatures[label]]
        for source, deps in lock.base_dependencies.items():
            for dep in dict.fromkeys(deps):
                counter[source, dep] += 1

    shared: dict[tuple[tuple[str, str], ...], dict[str, list[str]]] = {}
    for signature, counter in edge_counts.items():
        count = env_fork_counts[signature]
        adjacency: defaultdict[str, list[str]] = defaultdict(list)
        for (source, dep), seen in counter.items():
            if seen == count:
                adjacency[source].append(dep)
        shared[signature] = adjacency
    return shared


def _check_base_fork_agreement(
    name: str,
    per_target: Mapping[str, PinShape],
    groups: list[PinGroup],
    env_signatures: Mapping[str, tuple[tuple[str, str], ...]],
    env_fork_counts: Mapping[tuple[tuple[str, str], ...], int],
    env_base_names: Mapping[tuple[tuple[str, str], ...], frozenset[str]],
) -> None:
    """Reject a base dep whose forks within one env pin it differently.

    The env-only collapse in :func:`build_marker` needs a single
    (version, source) group spanning every fork of the environment.
    Divergent pins split the forks across groups, so every entry would
    keep its membership clause and none would fire when no member is
    selected: the base dependency would silently not install.
    """
    by_env: defaultdict[tuple[tuple[str, str], ...], list[str]] = defaultdict(list)
    for label in sorted(per_target):
        by_env[env_signatures[label]].append(label)
    for signature, labels in by_env.items():
        if len(labels) < env_fork_counts[signature]:
            continue
        if name not in env_base_names.get(signature, frozenset()):
            continue
        in_env = set(labels)
        widest = max(
            sum(1 for label in group_labels if label in in_env)
            for _, group_labels in groups
        )
        if widest >= env_fork_counts[signature]:
            continue
        forks = ", ".join(f"{label} -> {per_target[label].version}" for label in labels)
        msg = (
            f"{name}: the conflict forks of one environment pin this base"
            f" dependency differently ({forks}); no lockfile entry would"
            " install it when no conflicting member is selected"
        )
        raise DivergentBaseDependencyError(msg)


def _count(
    signatures: Iterable[tuple[tuple[str, str], ...]],
) -> dict[tuple[tuple[str, str], ...], int]:
    """Count how many forks each environment signature spans."""
    counts: defaultdict[tuple[tuple[str, str], ...], int] = defaultdict(int)
    for signature in signatures:
        counts[signature] += 1
    return counts


def _package_sort_key(package: PackageIdentity) -> tuple[str, str, str]:
    """Order package rows by name, version and marker."""
    return (
        str(package.name),
        str(package.version) if package.version else "",
        str(package.marker) if package.marker else "",
    )
