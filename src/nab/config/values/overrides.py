"""Read scoped package and index policies."""

from __future__ import annotations

__lazy_modules__ = (
    "collections",
    "itertools",
    "nab.config.values.project",
    "nab.config.values.scalars",
    "nab_provider.overrides",
    "nab_provider.policy",
    "nab_provider.requirements.pep508",
    "nab_resolver.diagnostics",
    "packaging.utils",
)

import itertools
from collections import defaultdict
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

from nab_provider.overrides import IndexOverride, PackageOverride
from nab_provider.policy import (
    BuildPolicy,
    DistPolicy,
    MetadataPolicy,
)
from nab_provider.requirements.pep508 import parse_requirement
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from ...policy_migrations import DIST_POLICY_REPLACEMENTS
from ..errors import SourceConfigError
from .project import parse_name
from .scalars import (
    parse_enum,
    parse_optional_bool,
    parse_requires_python,
    parse_string_list,
    parse_uploaded_prior_to,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from packaging.requirements import Requirement
    from typing_extensions import TypedDict

    class _OverridePolicy(TypedDict, total=False, closed=True):
        """Constructor arguments shared by package and index overrides."""

        dist_policy: DistPolicy
        dist_trust_unverified_deps: bool
        metadata_policy: MetadataPolicy
        assume_universal_deps: bool
        assume_consistent_metadata: bool
        cache_built_metadata: bool
        allow_zip_sdists: bool
        build_policy: BuildPolicy
        uploaded_prior_to: datetime
        uploaded_prior_to_disabled: bool


_DIST_POLICY_TABLE_KEYS = frozenset({"policy", "trust-unverified-deps"})


def _parse_dist_policy_value(value: object, where: str) -> DistPolicy:
    """Read an artifact policy or explain how to replace a combined policy."""
    if isinstance(value, str) and value in DIST_POLICY_REPLACEMENTS:
        replacement = DIST_POLICY_REPLACEMENTS[value]
        change = (
            f"set policy = {replacement!r} in the existing dist-policy table"
            if where.endswith(".policy")
            else f"use dist-policy = {replacement!r}"
        )
        placement = (
            "beside dist-policy" if where.endswith(".policy") else "at the same scope"
        )
        msg = (
            f"{where}: dist-policy = {value!r} was removed; {change} and"
            f" metadata-policy = 'prefer-wheel' {placement}"
        )
        raise SourceConfigError(msg)

    return parse_enum(value, where, DistPolicy, DistPolicy.WHEEL_OR_SDIST)


def parse_dist_policy(value: object, where: str) -> tuple[DistPolicy, bool]:
    """Parse ``dist-policy``: an enum string or a policy table.

    The table form ``{ policy = "...", trust-unverified-deps = bool }``
    folds the sdist-trust flag into the dist body.  Returns
    ``(policy, trust_unverified)``.
    """
    if not isinstance(value, dict):
        return (
            _parse_dist_policy_value(value, where),
            False,
        )

    unknown = sorted(set(value) - _DIST_POLICY_TABLE_KEYS)
    if unknown:
        msg = (
            f"{where} table has unknown key(s) {unknown!r};"
            f" expected {sorted(_DIST_POLICY_TABLE_KEYS)!r}"
        )
        raise SourceConfigError(msg)
    if "policy" not in value:
        msg = f"{where} table must set 'policy'"
        raise SourceConfigError(msg)

    policy = _parse_dist_policy_value(value["policy"], f"{where}.policy")
    trust = parse_optional_bool(
        f"{where}.trust-unverified-deps",
        value.get("trust-unverified-deps"),
        default=False,
    )
    return (policy, trust)


def parse_metadata_policy(value: object, where: str) -> MetadataPolicy:
    """Parse the dependency metadata source independently of install artifacts."""
    return parse_enum(value, where, MetadataPolicy, MetadataPolicy.MATCH_ARTIFACT)


_PACKAGE_OVERRIDE_BODY_KEYS = frozenset(
    {
        "dist-policy",
        "metadata-policy",
        "assume-universal-deps",
        "assume-consistent-metadata",
        "cache-built-metadata",
        "allow-zip-sdists",
        "build-policy",
        "uploaded-prior-to",
        "index",
        "strict",
        "dependencies",
        "requires-python",
        "provides-extra",
    }
)
# A [[tool.nab.package-rules]] entry carries a ``match`` selector plus body keys.
_PACKAGE_RULE_KEYS = frozenset({"match"}) | _PACKAGE_OVERRIDE_BODY_KEYS
_INDEX_OVERRIDE_KEYS = frozenset(
    {
        "dist-policy",
        "metadata-policy",
        "assume-universal-deps",
        "assume-consistent-metadata",
        "cache-built-metadata",
        "allow-zip-sdists",
        "build-policy",
        "uploaded-prior-to",
        "assume-fresh-seconds",
    }
)
# Override-body keys not supported yet; rejected so nothing inert ships.
# ``metadata`` is the nested-table form the flat body keys replace.
_OVERRIDE_DEFERRED_KEYS = frozenset(
    {"resolution", "prereleases", "source", "vcs", "metadata", "marker"}
)
# The policy fields a per-package override may carry per field name, mapping
# each to the offending-entry attribute used by the parse-time overlap check
# below.  uploaded-prior-to is one field set by either a cutoff datetime or
# the ``false`` disable form, so both forms share one row (see _override_sets).
_PACKAGE_POLICY_FIELDS = (
    ("dist-policy", "dist_policy"),
    ("metadata-policy", "metadata_policy"),
    ("dist-policy.trust-unverified-deps", "dist_trust_unverified_deps"),
    ("assume-universal-deps", "assume_universal_deps"),
    ("assume-consistent-metadata", "assume_consistent_metadata"),
    ("cache-built-metadata", "cache_built_metadata"),
    ("allow-zip-sdists", "allow_zip_sdists"),
    ("build-policy", "build_policy"),
    ("uploaded-prior-to", "uploaded_prior_to"),
    ("index", "index"),
    ("dependencies", "dependencies"),
    ("requires-python", "requires_python"),
    ("provides-extra", "provides_extra"),
)


def _package_table_hints(prefix: str | None) -> tuple[str, str]:
    """Name both override forms where the user declared them."""
    if prefix is None:
        return (
            "this plan's settings.packages table",
            "this plan's settings.package-rules array",
        )
    return f"[{prefix}packages.<name>]", f"[[{prefix}package-rules]]"


def parse_packages_sugar(
    value: object,
    where: str,
    *,
    anchor: datetime,
    key_prefix: str | None = "tool.nab.",
) -> list[PackageOverride]:
    """Parse name-keyed ``packages`` tables into per-package overrides.

    Each key is a PEP 508 requirement (a bare name, or a name plus a
    version specifier in a quoted key such as ``"numpy <= 1.21"``) and the
    sub-table is the override body. The key itself is the selector. The
    sugar form has no inner selector key.
    """
    if isinstance(value, list):
        packages, rules = _package_table_hints(key_prefix)
        report = DiagnosticMessage(
            f"{where} is the name-keyed table form ({packages})",
            suggestions=(
                Suggestion(
                    "for one body across several requirements use "
                    f"{rules} with match = [...]"
                ),
            ),
        )
        raise SourceConfigError(report)
    if not isinstance(value, dict):
        msg = (
            f"{where} must be a table keyed by package name, got {type(value).__name__}"
        )
        raise SourceConfigError(msg)

    out: list[PackageOverride] = []
    # TOML tables are unordered; canonicalize before producing a sequence.
    for key, body in sorted(value.items()):
        entry = f"{where}.{key!r}"
        requirement = _requirement_from_selector(key, entry)
        if not isinstance(body, dict):
            msg = f"{entry} must be a table, got {type(body).__name__}"
            raise SourceConfigError(msg)
        _reject_deferred(body, entry)
        unknown = sorted(set(body) - _PACKAGE_OVERRIDE_BODY_KEYS)
        if unknown:
            msg = (
                f"{entry}: unknown override key(s) {unknown!r}; expected body"
                f" keys {sorted(_PACKAGE_OVERRIDE_BODY_KEYS)!r}"
            )
            raise SourceConfigError(msg)

        out.extend(
            _build_package_overrides(
                (requirement,),
                body,
                entry,
                anchor=anchor,
                name_keyed=True,
            )
        )

    return out


def parse_package_rules(
    value: object,
    where: str,
    *,
    anchor: datetime,
    key_prefix: str | None = "tool.nab.",
) -> list[PackageOverride]:
    """Parse ``package-rules`` arrays of tables into per-package overrides.

    Each entry's ``match`` selector lists PEP 508 requirements (name plus
    an optional version specifier); the body applies to every one, so a
    single rule can cover many packages (e.g. routing a namespace to one
    index).
    """
    if not isinstance(value, list):
        packages, rules = _package_table_hints(key_prefix)
        report = DiagnosticMessage(
            f"{where} must be an array of tables ({rules})",
            suggestions=(
                Suggestion(
                    "for per-package policy keyed by name use "
                    f"{packages}.  Got {type(value).__name__}"
                ),
            ),
        )
        raise SourceConfigError(report)

    out: list[PackageOverride] = []
    for i, entry in enumerate(value):
        out.extend(_parse_package_rule_entry(entry, where, i, anchor=anchor))
    return out


def _parse_package_rule_entry(
    entry: object,
    label: str,
    index: int,
    *,
    anchor: datetime,
) -> list[PackageOverride]:
    where = f"{label}[{index}]"
    if not isinstance(entry, dict):
        msg = f"{where} must be a table, got {type(entry).__name__}"
        raise SourceConfigError(msg)
    _reject_deferred(entry, where)
    unknown = sorted(set(entry) - _PACKAGE_RULE_KEYS)
    if unknown:
        msg = (
            f"{where}: unknown override key(s) {unknown!r}; expected 'match'"
            f" and body keys {sorted(_PACKAGE_OVERRIDE_BODY_KEYS)!r}"
        )
        raise SourceConfigError(msg)

    requirements = _parse_match(entry.get("match"), where)
    if not requirements:
        msg = (
            f"{where} must carry a 'match' selector listing at least one"
            " PEP 508 requirement"
        )
        raise SourceConfigError(msg)

    body = {key: val for key, val in entry.items() if key != "match"}
    return _build_package_overrides(requirements, body, where, anchor=anchor)


def _build_package_overrides(
    requirements: tuple[Requirement, ...],
    body: Mapping[str, object],
    where: str,
    *,
    anchor: datetime,
    name_keyed: bool = False,
) -> list[PackageOverride]:
    """Turn a validated selector and body into one override per requirement."""
    policy = _parse_override_policy(body, where, anchor=anchor)
    route = _parse_override_index(body, where)
    dependencies = _parse_override_dependencies(body.get("dependencies"), where)
    requires_python = _parse_override_requires_python(
        body.get("requires-python"), where
    )
    provides_extra = _parse_override_provides_extra(body.get("provides-extra"), where)

    if not policy and all(
        value is None
        for value in (route, dependencies, requires_python, provides_extra)
    ):
        msg = (
            f"{where} sets no policy; an entry must set at least one of"
            f" {sorted(_PACKAGE_OVERRIDE_BODY_KEYS)!r}"
        )
        raise SourceConfigError(msg)

    if route is not None:
        for requirement in requirements:
            if str(requirement.specifier):
                msg = (
                    f"{where}.index routing requires bare-name requirements"
                    " (no version specifier); routing decides where to fetch a"
                    " listing before any version is known, but"
                    f" {str(requirement)!r} is version-scoped"
                )
                raise SourceConfigError(msg)

    return [
        PackageOverride(
            requirement=requirement,
            name=canonicalize_name(requirement.name),
            version_range=requirement.specifier.to_range(),
            index=route,
            dependencies=dependencies,
            requires_python=requires_python,
            provides_extra=provides_extra,
            name_keyed=name_keyed,
            source_label=where,
            **policy,
        )
        for requirement in requirements
    ]


def _requirement_from_selector(raw: str, where: str) -> Requirement:
    """Parse one selector into a name-plus-optional-specifier requirement.

    Extras, markers, and URLs are rejected: a selector carries only a
    package name and an optional version specifier.
    """
    try:
        requirement = parse_requirement(raw)
        # a specifier defers parsing its versions; to_range() forces it
        requirement.specifier.to_range()
    except ValueError as exc:
        msg = f"{where} entry {raw!r} is not a valid PEP 508 requirement"
        raise SourceConfigError(msg) from exc
    if requirement.extras or requirement.marker is not None or requirement.url:
        msg = (
            f"{where} entry {raw!r} may carry only a name and an optional"
            " version specifier; extras, markers, and URLs are not supported"
            " on the override surface"
        )
        raise SourceConfigError(msg)
    return requirement


def check_package_override_overlap(
    overrides: tuple[PackageOverride, ...],
) -> None:
    """Reject two per-package entries setting one field for overlapping ranges.

    For each (canonical name, policy field) the entries that set the field
    must have pairwise-disjoint version ranges.  Two ranges overlap when
    ``not (range_a & range_b).is_empty``.  A bare-name requirement is the
    full range, so it overlaps every range for that package; in
    particular two routing entries for one package always conflict.
    """
    for field, attr in _PACKAGE_POLICY_FIELDS:
        by_name: defaultdict[str, list[PackageOverride]] = defaultdict(list)
        for entry in overrides:
            if _override_sets(entry, attr):
                by_name[entry.name].append(entry)
        for name, entries in by_name.items():
            for left, right in itertools.combinations(entries, 2):
                if not (left.version_range & right.version_range).is_empty:
                    msg = (
                        f"two per-package overrides for {name!r} both set"
                        f" {field!r} for overlapping versions:"
                        f" {str(left.requirement)!r} and"
                        f" {str(right.requirement)!r}.  Per-package overrides for"
                        " one field must cover disjoint version ranges."
                    )
                    raise SourceConfigError(msg)


def _override_sets(override: PackageOverride, attr: str) -> bool:
    """Whether ``override`` carries the policy field tracked by ``attr``.

    uploaded-prior-to counts as set by either a cutoff datetime or the
    ``false`` disable form, so a cutoff entry and a disable entry for one
    package with overlapping ranges still conflict.
    """
    if attr == "uploaded_prior_to":
        return override.uploaded_prior_to is not None or (
            override.uploaded_prior_to_disabled
        )
    return getattr(override, attr) is not None


def _reject_deferred(
    entry: Mapping[str, object], where: str, *, flat_metadata_advice: bool = True
) -> None:
    """Reject override-body keys that are not supported.

    ``flat_metadata_advice`` controls the package-surface hint to set
    metadata via flat body keys. The index passes ``False`` because it
    rejects those keys.
    """
    deferred = sorted(set(entry) & _OVERRIDE_DEFERRED_KEYS)
    if deferred:
        msg = f"{where}: key(s) {deferred!r} are not supported"
        if flat_metadata_advice and "metadata" in deferred:
            raise SourceConfigError(
                DiagnosticMessage(
                    msg,
                    suggestions=(
                        Suggestion(
                            "set metadata as the flat body keys 'dependencies', "
                            "'requires-python', and 'provides-extra' instead"
                        ),
                    ),
                )
            )
        raise SourceConfigError(msg)


def parse_index_overrides(
    value: object,
    where: str,
    *,
    anchor: datetime,
) -> dict[str, IndexOverride]:
    """Parse ``[tool.nab.index.<name>]`` into a name-keyed policy map.

    Each key must name a declared ``[[tool.nab.indexes]]`` entry, checked
    post-merge on the resolve path because this parser does not see the
    declared set.  The body sets policy fields only (no routing, no version
    scope); the override applies to every package served from that index.
    """
    if not isinstance(value, dict):
        msg = f"{where} must be a table keyed by index name, got {type(value).__name__}"
        raise SourceConfigError(msg)

    return {
        name: _parse_index_override_body(body, f"{where}.{name}", anchor=anchor)
        for name, body in value.items()
    }


def _parse_index_override_body(
    body: object, where: str, *, anchor: datetime
) -> IndexOverride:
    if not isinstance(body, dict):
        msg = f"{where} must be a table, got {type(body).__name__}"
        raise SourceConfigError(msg)

    _reject_deferred(body, where, flat_metadata_advice=False)
    unknown = sorted(set(body) - _INDEX_OVERRIDE_KEYS)
    if unknown:
        msg = (
            f"{where}: unknown override key(s) {unknown!r}; expected body keys"
            f" {sorted(_INDEX_OVERRIDE_KEYS)!r} (per-index overrides carry no"
            " routing and no version scope)"
        )
        raise SourceConfigError(msg)

    policy = _parse_override_policy(body, where, anchor=anchor)
    assume_fresh_seconds = _parse_index_assume_fresh(
        body.get("assume-fresh-seconds"), where
    )

    if not policy and assume_fresh_seconds is None:
        msg = (
            f"{where} sets no policy; an entry must set at least one of"
            f" {sorted(_INDEX_OVERRIDE_KEYS)!r}"
        )
        raise SourceConfigError(msg)

    return IndexOverride(assume_fresh_seconds=assume_fresh_seconds, **policy)


def _parse_override_policy(
    body: Mapping[str, object], where: str, *, anchor: datetime
) -> _OverridePolicy:
    """Read the shared policy fields, retaining explicit false values."""
    policy = _parse_override_dist(body.get("dist-policy"), where)
    if "metadata-policy" in body:
        policy["metadata_policy"] = parse_metadata_policy(
            body["metadata-policy"], f"{where}.metadata-policy"
        )

    if "assume-universal-deps" in body:
        policy["assume_universal_deps"] = parse_optional_bool(
            f"{where}.assume-universal-deps",
            body["assume-universal-deps"],
            default=False,
        )
    if "assume-consistent-metadata" in body:
        policy["assume_consistent_metadata"] = parse_optional_bool(
            f"{where}.assume-consistent-metadata",
            body["assume-consistent-metadata"],
            default=False,
        )
    if "cache-built-metadata" in body:
        policy["cache_built_metadata"] = parse_optional_bool(
            f"{where}.cache-built-metadata", body["cache-built-metadata"], default=False
        )
    if "allow-zip-sdists" in body:
        policy["allow_zip_sdists"] = parse_optional_bool(
            f"{where}.allow-zip-sdists", body["allow-zip-sdists"], default=False
        )

    if "build-policy" in body:
        policy["build_policy"] = parse_enum(
            body["build-policy"],
            f"{where}.build-policy",
            BuildPolicy,
            BuildPolicy.NEVER,
        )

    if "uploaded-prior-to" in body:
        cutoff = body["uploaded-prior-to"]
        if cutoff is False:
            policy["uploaded_prior_to_disabled"] = True
        else:
            policy["uploaded_prior_to"] = _parse_override_cutoff(
                cutoff, where, anchor=anchor
            )
    return policy


def _parse_match(value: object, where: str) -> tuple[Requirement, ...]:
    """Parse a ``match`` selector into PEP 508 requirements.

    Each entry is a requirement of name plus an optional version
    specifier; extras, markers, and URLs are rejected.  A bare name means
    all versions; a version specifier scopes the entry to matching ones.
    """
    if value is None:
        return ()
    names = parse_string_list(value, f"{where}.match")
    return tuple(_requirement_from_selector(raw, f"{where}.match") for raw in names)


def _parse_override_dist(value: object, where: str) -> _OverridePolicy:
    """Parse the ``dist-policy`` body: an enum string or a policy table.

    The table form ``{ policy = ..., trust-unverified-deps = bool }``
    folds the sdist-trust flag into the dist body.
    """
    if value is None:
        return {}
    if isinstance(value, str):
        return {"dist_policy": _parse_dist_policy_value(value, f"{where}.dist-policy")}
    if not isinstance(value, dict):
        msg = (
            f"{where}.dist-policy must be a policy string or a table"
            f" {{ policy, trust-unverified-deps }}, got {type(value).__name__}"
        )
        raise SourceConfigError(msg)
    unknown = sorted(set(value) - _DIST_POLICY_TABLE_KEYS)
    if unknown:
        msg = (
            f"{where}.dist-policy has unknown key(s) {unknown!r};"
            f" expected {sorted(_DIST_POLICY_TABLE_KEYS)!r}"
        )
        raise SourceConfigError(msg)
    if "policy" not in value:
        msg = f"{where}.dist-policy table must set 'policy'"
        raise SourceConfigError(msg)

    policy = _parse_dist_policy_value(value["policy"], f"{where}.dist-policy.policy")
    result: _OverridePolicy = {"dist_policy": policy}
    trust = value.get("trust-unverified-deps")
    if trust is not None:
        if not isinstance(trust, bool):
            msg = f"{where}.dist-policy.trust-unverified-deps must be a boolean"
            raise SourceConfigError(msg)

        result["dist_trust_unverified_deps"] = trust
    return result


def _parse_override_cutoff(value: object, where: str, *, anchor: datetime) -> datetime:
    """Read an enabled cutoff, naming the disable option on a boolean mistake."""
    if value is True:
        report = DiagnosticMessage(
            (f"{where}.uploaded-prior-to: ``true`` is not a valid value"),
            suggestions=(
                Suggestion(
                    "use ``false`` to disable the cutoff or a datetime / 'PnD' "
                    "duration to set a window"
                ),
            ),
        )
        raise SourceConfigError(report)
    return parse_uploaded_prior_to(value, f"{where}.uploaded-prior-to", anchor=anchor)


def _parse_index_assume_fresh(value: object, where: str) -> int | None:
    """Parse ``assume-fresh-seconds``: a positive integer number of seconds."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        msg = (
            f"{where}.assume-fresh-seconds must be a positive integer number of"
            f" seconds, got {value!r}"
        )
        raise SourceConfigError(msg)
    return value


def _parse_override_requires_python(value: object, where: str) -> str | None:
    """Parse a per-package ``requires-python`` override, naming the entry.

    An absent key (``None``) means no override; a present value delegates
    to :func:`parse_requires_python` for PEP 440 validation, prefixing the
    ``where`` selector on failure so the message names the offending entry.
    """
    if value is None:
        return None

    return parse_requires_python(value, f"{where}.requires-python")


def _parse_override_dependencies(
    value: object, where: str
) -> tuple[Requirement, ...] | None:
    """Parse the ``dependencies`` body: PEP 508 strings that replace deps.

    The list replaces a package's declared runtime dependencies for the
    matched version range.  Each item is a full PEP 508 dependency
    *value*, so extras, markers, and version specifiers are all legal
    (unlike the override *key*, which :func:`_requirement_from_selector`
    restricts to a name plus specifier).  A present-but-empty list is
    stored as ``()`` (replace with zero deps), distinct from the key
    being absent (``None``).
    """
    if value is None:
        return None

    if not isinstance(value, list):
        msg = (
            f"{where}.dependencies must be a list of PEP 508 requirement"
            f" strings, got {type(value).__name__}"
        )
        raise SourceConfigError(msg)

    out: list[Requirement] = []
    for i, item in enumerate(value):
        if not isinstance(item, str):
            msg = (
                f"{where}.dependencies[{i}] must be a string, got {type(item).__name__}"
            )
            raise SourceConfigError(msg)

        try:
            requirement = parse_requirement(item)
            # a specifier defers parsing its versions; to_range() forces it
            requirement.specifier.to_range()
        except ValueError as exc:
            msg = (
                f"{where}.dependencies[{i}] is not a valid PEP 508"
                f" requirement: {item!r}"
            )
            raise SourceConfigError(msg) from exc
        out.append(requirement)
    return tuple(out)


def _parse_override_provides_extra(value: object, where: str) -> tuple[str, ...] | None:
    """Parse the ``provides-extra`` body: the extras the override declares.

    A TOML array of extra names, each normalised per PEP 685 like a parsed
    ``Provides-Extra``, so equivalent extra names compare equal. A
    present-but-empty list is stored as ``()`` (declares no extras), distinct
    from the key being absent (``None``).
    """
    if value is None:
        return None

    if not isinstance(value, list):
        msg = (
            f"{where}.provides-extra must be a list of extra names, got"
            f" {type(value).__name__}"
        )
        raise SourceConfigError(msg)

    return tuple(
        parse_name(item, f"{where}.provides-extra[{i}]", "extra")
        for i, item in enumerate(value)
    )


def _parse_override_index(entry: Mapping[str, object], where: str) -> str | None:
    """Parse the routing ``index`` body and validate its ``strict`` flag.

    The route is always a strict pin to one index, so ``strict`` only
    accepts ``true``.  ``strict = false`` is rejected: fallthrough on a
    miss is not cleanly wireable through the single-index-pin router this
    release ships.

    The route-names-a-declared-index check runs post-merge on the resolve
    path, because this parser does not see the declared set.
    """
    route = entry.get("index")
    if route is not None and not isinstance(route, str):
        msg = f"{where}.index must be a string, got {type(route).__name__}"
        raise SourceConfigError(msg)
    if "strict" not in entry:
        return route
    if route is None:
        msg = f"{where}.strict is only meaningful alongside an 'index' route"
        raise SourceConfigError(msg)
    strict = entry["strict"]
    if not isinstance(strict, bool):
        msg = f"{where}.strict must be a boolean, got {type(strict).__name__}"
        raise SourceConfigError(msg)
    if not strict:
        msg = (
            f"{where}.strict = false (fallthrough routing) is not supported in"
            " this release; the index route is always a strict pin"
        )
        raise SourceConfigError(msg)
    return route
