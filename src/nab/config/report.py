"""Render configuration values, their sources, and CLI override records."""

from __future__ import annotations

__lazy_modules__ = (
    "nab.config.assignments",
    "nab.config.errors",
    "nab.config.ladder",
    "nab.config.subflags",
)

from typing import TYPE_CHECKING

from .._cli.definition.model import Scope
from .assignments import CliSetting
from .errors import SourceConfigError
from .ladder import BY_KEY, SourceKind
from .registry import OPTIONS
from .subflags import CliTable, render_cli_table

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from .._cli.definition.model import Opt
    from .ladder import EffectiveValue, RejectedLayer


def _ordered(effective: Mapping[str, EffectiveValue]) -> list[EffectiveValue]:
    return [effective[spec.name] for spec in OPTIONS]


# Column widths for ``nab config list``. The final origin column is unpadded.
_LIST_KEY_W = 20
_LIST_VALUE_W = 20
_LIST_SCOPE_W = 9
# Status column width for ``nab config explain`` (winner/shadowed/rejected).
_EXPLAIN_STATUS_W = 9

# Documentation paths in the checkout and published site.
_DOCS_SITE = "https://nab.readthedocs.io/en/stable/"


def orphan_rejections(
    rejected: Iterable[RejectedLayer],
) -> tuple[RejectedLayer, ...]:
    """Return rejections that name no registry option."""
    return tuple(rej for rej in rejected if rej.key not in BY_KEY)


def render_list(
    effective: Mapping[str, EffectiveValue],
    *,
    rejected: Iterable[RejectedLayer] = (),
) -> str:
    """Render effective options and any rejected sources."""
    header = (
        f"{'key':<{_LIST_KEY_W}} {'value':<{_LIST_VALUE_W}}"
        f" {'scope':<{_LIST_SCOPE_W}} origin"
    )
    lines = [header]
    for ev in _ordered(effective):
        rendered = ev.spec.render(ev.value)
        lines.append(
            f"{ev.spec.name:<{_LIST_KEY_W}} {rendered:<{_LIST_VALUE_W}}"
            f" {ev.origin.scope:<{_LIST_SCOPE_W}} {ev.origin.label}"
        )
    rejected = tuple(rejected)
    if rejected:
        lines.append("")
        lines.append("rejected:")
        lines.extend(
            f"  {rej.origin.scope:<{_LIST_SCOPE_W}} {rej.origin.label}"
            f"  {rej.key}: {rej.reason}"
            for rej in rejected
        )
    return "\n".join(lines) + "\n"


def render_get(effective: Mapping[str, EffectiveValue], key: str) -> str:
    """Render only the effective value of ``key``."""
    ev = _require_key(effective, key)
    return ev.spec.render(ev.value) + "\n"


def render_explain(
    effective: Mapping[str, EffectiveValue],
    key: str,
    *,
    include_rejected: bool = False,
) -> str:
    """Render an option's help, documentation, and source stack.

    Sources are ``winner``, ``shadowed``, ``merged``, or ``rejected``.
    """
    ev = _require_key(effective, key)
    header = f"{key} ({ev.spec.scope_name}, {ev.spec.type_label})"
    lines = [
        f"{header} = {ev.spec.render(ev.value)}",
        f"  {ev.spec.help}",
        f"  see {docs_url(ev.spec)}",
    ]
    winner_index = len(ev.stack) - 1
    for i, (origin, value) in enumerate(ev.stack):
        winner = i == winner_index
        gutter = ">" if winner else " "
        status = _explain_status(ev, i, winner_index)
        if winner and isinstance(ev.cli_table, CliSetting):
            rendered = ev.cli_table.display
        elif winner and isinstance(ev.cli_table, CliTable):
            rendered = render_cli_table(ev.cli_table)
        else:
            rendered = ev.spec.render(value)
        lines.append(
            f"{gutter} {origin.scope:<{_LIST_SCOPE_W}} {rendered:<{_LIST_VALUE_W}}"
            f" {status:<{_EXPLAIN_STATUS_W}} {origin.label}"
        )
    if include_rejected:
        lines.extend(
            f"  {rej.origin.scope:<{_LIST_SCOPE_W}} {'-':<{_LIST_VALUE_W}}"
            f" {'rejected':<{_EXPLAIN_STATUS_W}} {rej.origin.label} ({rej.reason})"
            for rej in ev.rejected
        )
    return "\n".join(lines) + "\n"


def _explain_status(ev: EffectiveValue, index: int, winner_index: int) -> str:
    """Return whether one source won, supplied the fold base, or lost.

    Only the winner's predecessor can supply keys omitted from a CLI table.
    """
    if index == winner_index:
        return "winner"
    if isinstance(ev.cli_table, CliTable) and index == winner_index - 1:
        return "merged"
    return "shadowed"


def docs_url(row: Opt) -> str:
    """Return the published URL of the page named by ``row``."""
    page = row.docs.removesuffix(".md")
    return f"{_DOCS_SITE}{page}.html"


def _require_key(effective: Mapping[str, EffectiveValue], key: str) -> EffectiveValue:
    ev = effective.get(key)
    if ev is None:
        valid = sorted(BY_KEY)
        msg = f"unknown config key {key!r}; known keys are {valid!r}"
        raise SourceConfigError(msg)
    return ev


def project_cli_override_records(
    effective: Mapping[str, EffectiveValue],
) -> tuple[tuple[str, str], ...]:
    """Record project CLI overrides for lock provenance and notices.

    Whole assignments keep their scope; table flags keep their supplied arguments.
    """
    records: list[tuple[str, str]] = []
    for spec in OPTIONS:
        if spec.scope is not Scope.PROJECT:
            continue

        ev = effective[spec.name]
        if isinstance(ev.cli_table, CliSetting):
            records.append(("--setting", ev.cli_table.display))
            continue

        if ev.cli_table is not None:
            records.extend((key.flag, key.written) for key in ev.cli_table.keys)
            continue

        if ev.origin.kind is not SourceKind.CLI or spec.cli_flag is None:
            continue

        records.append((spec.cli_flag, ev.spec.render(ev.value)))

    return tuple(records)


def project_cli_override_notice(
    effective: Mapping[str, EffectiveValue],
    *,
    produces_lock: bool = True,
) -> str | None:
    """Reproducibility notice for any PROJECT option set on the CLI.

    Returns a notice listing every PROJECT override that came from the CLI
    rung; ``None`` when no PROJECT option was set on the CLI.

    ``produces_lock`` tailors the wording: ``nab lock`` produces a lock, so
    the notice warns the lock will not derive from the committed files; the
    read-only ``nab config`` inspector produces no lock, so it warns only
    that the displayed values reflect a CLI override.
    """
    records = project_cli_override_records(effective)
    if not records:
        return None
    if produces_lock:
        header = (
            "notice: project-scope overrides were applied from the CLI; the lock"
            " they produce does not derive from the committed pyproject/nab.toml"
            " alone:"
        )
    else:
        header = (
            "notice: project-scope overrides were applied from the CLI; the"
            " values below reflect that override, not the committed"
            " pyproject/nab.toml alone:"
        )
    lines = [header]
    lines.extend(f"  {flag} -> {rendered}" for flag, rendered in records)
    return "\n".join(lines) + "\n"
