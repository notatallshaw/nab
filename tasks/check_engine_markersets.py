"""Check that the resolve engine does not reach nab's marker sets.

The marker algebra is its own distribution, ``nab-markersets``. Hosts can
use the resolve engine without importing that algebra.

Two rules, both computed statically over the shipped ``src`` trees.

``use``
    No definition in a marker-set module may be reachable through the
    use graph from the engine entry point.

``import``
    Importing a module runs its module-level imports, so a module in the
    engine's import closure that imports marker sets makes a host vendoring
    the engine take nab-markersets with it, even when nothing calls it.
    Reject such eager imports.

The walk starts at the engine definition and the statements run on import.
It follows explicit imports and named references, including module aliases.
Dynamically constructed imports and attribute names are outside its scope.

Run directly::

    python tasks/check_engine_markersets.py [-v]
"""

from __future__ import annotations

import argparse
import ast
import sys
from collections import deque
from importlib.util import resolve_name
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

# Direct script invocations need the checkout root, including under python -I.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tasks.source import parse_module

if TYPE_CHECKING:
    from collections.abc import Iterator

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

_MARKER_SET_PREFIXES = tuple(f"{module}." for module in MARKER_SET_MODULES)

# A host can use this entry point without the marker algebra.
ENGINE_MODULE = "nab_project._resolve.engine"
ENGINE_ENTRY = "resolve_with_micro_narrowing"


def _is_type_checking(test: ast.expr) -> bool:
    return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
        isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
    )


def _is_marker_set_module(name: str) -> bool:
    """Recognize the public marker API and its internal algebra modules."""
    return name in MARKER_SET_MODULES or name.startswith(_MARKER_SET_PREFIXES)


def _runtime_nodes(node: ast.AST, *, module_scope: bool = False) -> Iterator[ast.AST]:
    """Walk a reached definition or statement, skipping type-only branches."""
    importing = isinstance(node, ast.Module)
    pending = deque([node])
    while pending:
        current = pending.popleft()
        yield current
        if isinstance(current, ast.If):
            test = current.test
            if _is_type_checking(test):
                pending.extend(current.orelse)
                continue
            if (
                isinstance(test, ast.UnaryOp)
                and isinstance(test.op, ast.Not)
                and _is_type_checking(test.operand)
            ):
                pending.extend(current.body)
                continue

        # A conditional import binds a global name. A class or function
        # introduces its own scope, even when its body runs on import.
        if module_scope and isinstance(
            current, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            continue

        # Class bodies run on import. Functions only evaluate their decorators
        # and defaults until the walk reaches the function itself.
        if importing and isinstance(
            current, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda
        ):
            if not isinstance(current, ast.Lambda):
                pending.extend(current.decorator_list)
            pending.extend(current.args.defaults)
            pending.extend(arg for arg in current.args.kw_defaults if arg is not None)
            continue

        pending.extend(ast.iter_child_nodes(current))


class _Import(NamedTuple):
    """The import path and the object a local reference resolves to."""

    path: str
    local_name: str
    bound_path: str
    line: int


class Module:
    """Definitions, bindings and top-level imports in a shipped module."""

    def __init__(self, name: str, path: Path, *, is_package: bool) -> None:
        """Parse ``path`` and record what it defines, binds and imports."""
        self.name = name
        self.package = name if is_package else name.rpartition(".")[0]
        self.tree = parse_module(path)
        self.defs: dict[str, ast.AST] = {}
        self.bindings: dict[str, str] = {}

        for node in _runtime_nodes(self.tree, module_scope=True):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
                self.defs[node.name] = node
            elif isinstance(node, ast.Import | ast.ImportFrom):
                for item in self.import_bindings(node):
                    self.bindings[item.local_name] = item.bound_path

    def import_bindings(self, node: ast.Import | ast.ImportFrom) -> Iterator[_Import]:
        """Resolve import paths without executing the code under test."""
        if isinstance(node, ast.Import):
            for alias in node.names:
                # ``import a.b`` binds a. With an alias the name refers to a.b.
                root = alias.name.partition(".")[0]
                yield _Import(
                    alias.name,
                    alias.asname or root,
                    alias.name if alias.asname else root,
                    node.lineno,
                )
            return

        base = resolve_name("." * node.level + (node.module or ""), self.package)
        for alias in node.names:
            target = f"{base}.{alias.name}"
            yield _Import(target, alias.asname or alias.name, target, node.lineno)


def load_modules() -> dict[str, Module]:
    """Parse every shipped module in the workspace, keyed by dotted name."""
    modules: dict[str, Module] = {}
    for top, relative in TREES.items():
        tree = REPO_ROOT / relative
        for path in sorted(tree.rglob("*.py")):
            parts = list(path.relative_to(tree).with_suffix("").parts)
            package = parts[-1] == "__init__"
            if package:
                parts.pop()
            name = ".".join([top, *parts])
            modules[name] = Module(name, path, is_package=package)
    return modules


def _reference(node: ast.expr) -> str | None:
    """Return a dotted name for an attribute reached through a module name."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value

    if not isinstance(node, ast.Name):
        return None

    return ".".join((node.id, *reversed(parts)))


class Walk:
    """Imports and definitions reachable from the engine."""

    def __init__(self, modules: dict[str, Module]) -> None:
        """Start an empty walk over the shipped modules."""
        self.modules = modules
        self.imported: set[str] = set()
        self.visited: set[str] = set()
        self.violations: set[tuple[str, int, str]] = set()
        self.queue: deque[str] = deque()

    def run(self, module: str, name: str) -> bool:
        """Walk the engine and report whether the entry point exists."""
        self.import_module(module)
        if not self.follow_definition(f"{module}.{name}"):
            return False

        while self.queue:
            self.follow_definition(self.queue.popleft())
        return True

    def follow_definition(self, path: str) -> bool:
        """Follow re-exports until we find code to inspect or reach a cycle."""
        while path not in self.visited:
            self.visited.add(path)
            parent, _, symbol = path.rpartition(".")
            owner = self.modules.get(parent)
            if owner is None:
                return False

            if symbol in owner.defs:
                self.follow_code(owner, owner.defs[symbol])
                return True
            if symbol not in owner.bindings:
                return False

            path = owner.bindings[symbol]
        return False

    def import_module(self, name: str) -> None:
        """Load every package on the import path, including sibling modules."""
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            prefix = ".".join(parts[:i])
            if prefix in self.imported or prefix not in self.modules:
                continue

            # Record the module first so mutually importing packages stop here.
            self.imported.add(prefix)
            module = self.modules[prefix]
            self.follow_code(module, module.tree)

    def follow_import(self, module: Module, item: _Import) -> None:
        """Follow an import even if the code never reads the bound name."""
        if _is_marker_set_module(item.path):
            self.violations.add((module.name, item.line, item.path))

        self.import_module(item.path)

    def follow_code(self, module: Module, node: ast.AST) -> None:
        """Follow ordinary names and module-qualified references in reached code."""
        local: dict[str, str] = {}
        references: set[str] = set()

        for sub in _runtime_nodes(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                references.add(sub.id)
            elif isinstance(sub, ast.Attribute) and isinstance(sub.ctx, ast.Load):
                if path := _reference(sub):
                    references.add(path)
            elif isinstance(sub, ast.Import | ast.ImportFrom):
                for item in module.import_bindings(sub):
                    self.follow_import(module, item)
                    local[item.local_name] = item.bound_path

        # Resolve names after collecting imports so local aliases stay local.
        for ref in references:
            name, dot, rest = ref.partition(".")
            target = local.get(name) or module.bindings.get(name)
            if target:
                self.queue.append(target + dot + rest)
            elif name in module.defs:
                self.queue.append(f"{module.name}.{name}")


def check_engine(
    modules: dict[str, Module],
    *,
    entry: str = ENGINE_ENTRY,
    verbose: bool = False,
) -> int:
    """Reject a missing entry point or reachable marker algebra import."""
    walk = Walk(modules)
    if not walk.run(ENGINE_MODULE, entry):
        print(
            f"cannot find engine entry point {ENGINE_MODULE}.{entry}", file=sys.stderr
        )
        return 1

    if verbose:
        print(f"entry point:      {ENGINE_MODULE}.{entry}")
        print(f"modules imported: {len(walk.imported)}")
        print(f"names reached:    {len(walk.visited)}")

    if walk.violations:
        for source, line, target in sorted(walk.violations):
            print(f"{source}:{line} imports {target}", file=sys.stderr)
        return 1

    print(f"engine at {ENGINE_MODULE}.{entry} neither imports nor uses marker sets.")
    return 0


def main() -> int:
    """Check the import boundary for the workspace engine."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()
    return check_engine(load_modules(), verbose=args.verbose)


if __name__ == "__main__":
    raise SystemExit(main())
