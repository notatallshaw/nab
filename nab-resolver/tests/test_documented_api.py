"""Supported resolver import paths and package import behavior."""

from __future__ import annotations

import importlib

SUPPORTED_API = {
    "nab_resolver.diagnostics": {
        "DiagnosticMessage",
        "Suggestion",
        "error_message",
        "suggestion_lines",
    },
    "nab_resolver.testing": {
        "ProviderConformanceError",
        "ProviderScenario",
        "check_provider",
        "check_provider_scenarios",
        "check_resolution_scenarios",
    },
    "nab_resolver.errors": {
        "ResolutionError",
        "ResolutionInvariantError",
        "ResolutionLimitError",
        "ResolutionStalledError",
        "ResolutionTerminatedError",
    },
    "nab_resolver.priority": {"compute_tier"},
    "nab_resolver.ranges": {"IntegerRangeMembership", "Range"},
    "nab_resolver.resolver": {
        "BaseProvider",
        "DEFAULT_MAX_ITERATIONS",
        "Resolver",
        "ResolverObserver",
        "ResolverProvider",
        "ResolverStats",
        "Solution",
    },
    "nab_resolver.proofs": {
        "DependencyCause",
        "dependency_terms",
        "external_clauses",
        "select_dependency_causes",
    },
    "nab_resolver.result": {
        "IncompleteSelectionError",
        "dependency_origins",
        "walk_selected",
    },
    "nab_resolver.root": {"ROOT", "RootPackage"},
    "nab_resolver.types": {
        "DecisionPriority",
        "Incompatibility",
        "IncompatibilityCause",
        "RangeFactory",
        "RangeProtocol",
        "RootRequirement",
        "Term",
    },
}

# Module exports beyond the supported embedding API.
EXTRA_EXPORTS = {
    "nab_resolver.ranges": {
        "NEGATIVE_INFINITY",
        "POSITIVE_INFINITY",
        "Bound",
        "Interval",
    },
    "nab_resolver.types": {
        "IncompatibilityState",
        "PackageType",
        "RangeRelation",
        "RelationProtocol",
        "SetRelation",
        "VersionType",
    },
}


def test_supported_names_are_importable() -> None:
    missing: list[str] = []
    for module, names in sorted(SUPPORTED_API.items()):
        try:
            imported = importlib.import_module(module)
        except ModuleNotFoundError:
            missing.extend(f"{module}.{name}" for name in sorted(names))
            continue
        missing.extend(
            f"{module}.{name}" for name in sorted(names) if not hasattr(imported, name)
        )

    assert missing == [], f"supported but not importable: {missing}"


def test_public_exports_are_accounted_for() -> None:
    for module, names in SUPPORTED_API.items():
        declared = set(importlib.import_module(module).__all__)
        assert declared == names | EXTRA_EXPORTS.get(module, set()), module
