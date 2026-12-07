"""Report native development dependencies absent from standard dependency groups."""

from __future__ import annotations

from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name
from packaging.version import Version

from nab_provider.pep508 import parse_requirement
from nab_provider.requirements_file import iter_group_requirements
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from packaging.requirements import Requirement


def legacy_group_warnings(
    document: Mapping[str, object], formats: Iterable[str]
) -> Iterator[DiagnosticMessage]:
    """Check only the legacy declarations belonging to the selected lock formats."""
    tools = document.get("tool")
    if not isinstance(tools, dict):
        return

    standard = document.get("dependency-groups")
    groups: Mapping[str, object] = standard if isinstance(standard, dict) else {}
    for format_name in formats:
        tool = tools.get(format_name)
        if not isinstance(tool, dict) or not (legacy := tool.get("dev-dependencies")):
            continue

        declarations: Mapping[str, object] = (
            legacy
            if format_name == "pdm" and isinstance(legacy, dict)
            else {"dev": legacy}
        )
        for name, requirements in declarations.items():
            if not requirements:
                continue

            group = canonicalize_name(name)
            if _matching_group(
                groups, group, requirements, poetry=format_name == "poetry"
            ):
                continue

            destination = f"[dependency-groups].{group}"
            yield DiagnosticMessage(
                f"tool.{format_name}.dev-dependencies has requirements without a match "
                f"in {destination}",
                suggestions=(
                    Suggestion(
                        f"move the requirements to {destination} as PEP 508 strings "
                        f"and select it with --groups {group} or in the lock plan"
                    ),
                ),
            )


def _matching_group(
    groups: Mapping[str, object], name: str, legacy: object, *, poetry: bool
) -> bool:
    """Check for every legacy requirement in the effective standard group."""
    key = next((key for key in groups if canonicalize_name(key) == name), None)
    if key is None:
        return False

    try:
        ((_, standard),) = iter_group_requirements(groups, (key,))
        if poetry:
            if not isinstance(legacy, dict):
                return False

            old = [
                _poetry_requirement(package, value) for package, value in legacy.items()
            ]
        else:
            ((_, old),) = iter_group_requirements({**groups, key: legacy}, (key,))
    except (LookupError, ValueError):
        # This check is advisory even when a legacy entry cannot be translated.
        return False

    return set(old).issubset(standard)


def _poetry_requirement(name: str, value: object) -> Requirement:
    """Translate a legacy Poetry registry requirement for comparison."""
    fields = value if isinstance(value, dict) else {"version": value}
    version = fields.get("version", "*")
    extras = fields.get("extras", [])
    marker = fields.get("markers", "")
    if (
        fields.keys() - {"version", "extras", "markers"}
        or not isinstance(version, str)
        or not isinstance(extras, list)
        or not all(isinstance(extra, str) for extra in extras)
        or not isinstance(marker, str)
    ):
        msg = "expected a Poetry registry requirement"
        raise ValueError(msg)

    specifiers = ",".join(
        _poetry_specifier(part.strip()) for part in version.split(",")
    )
    extra_text = f"[{','.join(extras)}]" if extras else ""
    marker_text = f"; {marker}" if marker else ""
    return parse_requirement(f"{name}{extra_text}{specifiers}{marker_text}")


def _poetry_specifier(constraint: str) -> str:
    """Express Poetry's bare versions, caret and tilde limits in PEP 440."""
    if constraint in ("", "*"):
        return ""
    if constraint.startswith(("^", "~")) and not constraint.startswith("~="):
        lower = Version(constraint[1:].strip())
        release = lower.release
        if constraint.startswith("^"):
            pivot = next(
                (i for i, part in enumerate(release) if part), len(release) - 1
            )
        else:
            pivot = min(1, len(release) - 1)

        upper = ".".join(map(str, (*release[:pivot], release[pivot] + 1)))
        if lower.epoch:
            upper = f"{lower.epoch}!{upper}"
        return f">={lower},<{upper}"

    return f"=={constraint}" if constraint[0].isdigit() else constraint
