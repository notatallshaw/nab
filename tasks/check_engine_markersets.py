"""Check that the resolve engine does not reach nab's marker sets.

The marker algebra is its own distribution, ``nab-markersets``. Keeping the
engine from calling into it, and holding the modules that do import it to a
named list, is what lets the resolve path be read as one piece.

Two rules, both computed statically over the shipped ``src`` trees.

``use``
    No definition in a marker-set module may be reachable through the
    use graph from the engine entry point.

``import``
    Importing a module runs its module-level imports, so a module in the
    engine's import closure that imports marker sets makes a host vendoring
    the engine take nab-markersets with it, even when nothing calls it. Every
    such module must be on ``EXEMPT``, and an exemption that no longer fires is
    an error too.

The walk follows name loads and explicit imports inside reached definitions.

Run directly::

    python tasks/check_engine_markersets.py [-v]
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]

TREES = {
    "nab_project": "nab-project/src/nab_project",
    "nab_resolver": "nab-resolver/src/nab_resolver",
    "nab_candidates": "nab-candidates/src/nab_candidates",
    "nab_provider": "nab-provider/src/nab_provider",
    "nab_index": "nab-index/src/nab_index",
    "nab": "src/nab",
}

MARKER_SET_MODULES = frozenset(
    {
        "nab_markersets.markersets",
        "nab_markersets._algebra",
        "nab_markersets.conversions",
    }
)

# The engine entry point: what the walk reaches from here is what a host takes
# with it.
ENGINE_MODULE = "nab_project._resolve.engine"
ENGINE_ENTRY = "resolve_with_micro_narrowing"

# Empty: every definition in the engine module is walked.
ENGINE_GROUP = frozenset()

# Modules in the engine's import closure that import marker sets, each with
# why it is on the path. No other module may.
EXEMPT = {
    "nab_provider.target": (
        "variable_names serves marker_variables, which only the lock writer "
        "calls. The engine imports target for the micro-boundary helpers, so "
        "the module stays on the path either way."
    ),
    "nab_provider.marker_holds": (
        "Where the marker-set dependency lives so the engine does not import "
        "it. Reached here through target, requirements_file, "
        "and _provider.metadata_resolver."
    ),
}


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _is_marker_set_module(name: str) -> bool:
    """Recognize the public marker API and its internal algebra modules."""
    return name in MARKER_SET_MODULES or name.startswith("nab_markersets._algebra.")


def _name_loads(node: ast.AST) -> set[str]:
    return {
        sub.id
        for sub in ast.walk(node)
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load)
    }


def _assigned(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Assign):
        return [
            n.id for t in node.targets for n in ast.walk(t) if isinstance(n, ast.Name)
        ]
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return [node.target.id]
    return []


class Module:
    """One shipped module: its definitions, bindings and top-level imports."""

    def __init__(self, name: str, path: Path, *, is_package: bool) -> None:
        """Parse ``path`` and record what it defines, binds and imports."""
        self.name = name
        self.path = path
        self.is_package = is_package
        self.defs: dict[str, ast.AST] = {}
        self.bindings: dict[str, tuple[str, str]] = {}
        self.top_imports: list[tuple[str, int]] = []
        self.body_refs: set[str] = set()
        for node in ast.parse(path.read_text("utf-8")).body:
            if isinstance(node, ast.If) and _is_type_checking(node.test):
                continue
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                self.defs[node.name] = node
            elif isinstance(node, ast.Import | ast.ImportFrom):
                for bound, target, original in self.import_bindings(node):
                    self.top_imports.append((target, node.lineno))
                    self.bindings[bound] = (target, original)
            else:
                for target in _assigned(node):
                    self.defs[target] = node
                self.body_refs |= _name_loads(node)

    def base(self, level: int) -> str:
        """Return the package a relative import of ``level`` dots resolves against."""
        parts = self.name.split(".")
        if not self.is_package:
            parts = parts[:-1]
        drop = level - 1
        return ".".join(parts[: len(parts) - drop] if drop else parts)

    def absolute(self, node: ast.ImportFrom) -> str:
        """Return the dotted module ``node`` imports from, relative or not."""
        base = self.base(node.level) if node.level else ""
        if base and node.module:
            return f"{base}.{node.module}"
        return node.module or base

    def import_bindings(
        self, node: ast.Import | ast.ImportFrom
    ) -> Iterator[tuple[str, str, str]]:
        """Yield each local name, its source module and the imported member."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.asname or alias.name.split(".")[0], alias.name, "*module*"
            return

        target = self.absolute(node)
        for alias in node.names:
            bound = alias.asname or alias.name
            submodule = f"{target}.{alias.name}"
            if _is_marker_set_module(submodule):
                yield bound, submodule, "*module*"
            else:
                yield bound, target, alias.name


def load_modules() -> dict[str, Module]:
    """Parse every shipped module in the workspace, keyed by dotted name."""
    modules: dict[str, Module] = {}
    for top, relative in TREES.items():
        tree = REPO_ROOT / relative
        for path in sorted(tree.rglob("*.py")):
            parts = list(path.relative_to(tree).with_suffix("").parts)
            package = not parts or parts[-1] == "__init__"
            if parts and parts[-1] == "__init__":
                parts = parts[:-1]
            name = ".".join([top, *parts])
            modules[name] = Module(name, path, is_package=package)
    return modules


class Walk:
    """What an entry point imports, and which definitions it uses."""

    def __init__(self, modules: dict[str, Module], split: frozenset[str]) -> None:
        """Walk ``modules``.

        A non-empty ``split`` restricts entry to ``ENGINE_MODULE``.
        """
        self.modules = modules
        self.split = split
        self.imported: set[str] = set()
        self.visited: set[tuple[str, str]] = set()
        self.uses: list[tuple[str, str, str, str]] = []
        self.queue: deque[tuple[str, str]] = deque()

    def run(self, module: str, name: str) -> None:
        """Walk everything ``module.name`` reaches."""
        self.import_module(module)
        self.queue.append((module, name))
        while self.queue:
            current = self.queue.popleft()
            if current in self.visited:
                continue
            self.visited.add(current)
            self.visit(*current)

    def import_module(self, name: str) -> None:
        """Mark ``name`` and its parents imported, with their module-level imports."""
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            prefix = ".".join(parts[:i])
            if prefix in self.imported or prefix not in self.modules:
                continue
            self.imported.add(prefix)
            for target, _line in self.modules[prefix].top_imports:
                self.import_module(target)

    def visit(self, module_name: str, name: str) -> None:
        """Resolve one name: follow it into a sibling module, or into its body."""
        module = self.modules.get(module_name)
        if module is None:
            return
        if name in module.bindings:
            self.follow_import(module_name, name, *module.bindings[name])
            return
        node = module.defs.get(name)
        if node is None:
            return
        if self.split and module_name == ENGINE_MODULE and name not in self.split:
            return
        for ref in _name_loads(node):
            self.queue.append((module_name, ref))
        self.follow_deferred_imports(module, node)

    def follow_import(
        self, module_name: str, name: str, target: str, original: str
    ) -> None:
        """Record a cross-module use and queue the definition behind it."""
        self.uses.append((module_name, name, target, original))
        self.import_module(target)
        if original != "*module*":
            self.import_module(f"{target}.{original}")
            self.queue.append((target, original))

    def follow_deferred_imports(self, module: Module, node: ast.AST) -> None:
        """Follow the imports written inside a reached definition."""
        for sub in ast.walk(node):
            if isinstance(sub, ast.Import | ast.ImportFrom):
                for bound, target, original in module.import_bindings(sub):
                    self.follow_import(module.name, bound, target, original)


def check_engine(
    modules: dict[str, Module],
    exemptions: Mapping[str, str],
    *,
    entry: str = ENGINE_ENTRY,
    verbose: bool = False,
) -> int:
    """Check the engine's reachable definitions and module import exemptions."""
    walk = Walk(modules, ENGINE_GROUP)
    walk.run(ENGINE_MODULE, entry)

    used = sorted(
        f"{source}.{bound} -> {target}.{original}"
        for source, bound, target, original in walk.uses
        if _is_marker_set_module(target)
    )
    importers = {
        name: line
        for name in sorted(walk.imported)
        for target, line in modules[name].top_imports
        if _is_marker_set_module(target)
    }

    if verbose:
        print(f"entry point:      {ENGINE_MODULE}.{entry}")
        print(f"modules imported: {len(walk.imported)}")
        print(f"definitions used: {len(walk.visited)}")

    failures: list[str] = []
    if used:
        failures.append("the engine uses marker-set definitions:")
        failures += [f"  {entry}" for entry in used]

    unexpected = sorted(set(importers) - set(exemptions))
    if unexpected:
        failures.append("marker sets imported by a module with no exemption:")
        failures += [f"  {name}:{importers[name]}" for name in unexpected]

    stale = sorted(set(exemptions) - set(importers))
    if stale:
        failures.append("EXEMPT names a module that no longer imports marker sets:")
        failures += [f"  {name}" for name in stale]

    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1

    print(
        f"engine at {ENGINE_MODULE}.{entry} uses no marker-set definition; "
        f"{len(importers)} exempt modules import them, all accounted for."
    )
    if verbose:
        for name in sorted(importers):
            print(f"  {name}:{importers[name]}  {exemptions[name]}")
    return 0


def main() -> int:
    """Check the import boundary for the workspace engine."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    return check_engine(load_modules(), EXEMPT, verbose=args.verbose)


if __name__ == "__main__":
    raise SystemExit(main())
