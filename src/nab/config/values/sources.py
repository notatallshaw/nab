"""Read index declarations and direct source policies."""

from __future__ import annotations

__lazy_modules__ = (
    "nab.config.values.scalars",
    "nab_index.file_urls",
    "nab_project.paths",
    "nab_provider.index.config",
    "nab_provider.sources.archive",
    "nab_provider.sources.subdirectory",
    "nab_provider.sources.vcs_admission",
    "nab_resolver.diagnostics",
    "packaging.utils",
    "urllib.parse",
)

from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from packaging.utils import InvalidName, canonicalize_name

from nab_index.file_urls import is_file_url
from nab_project.paths import resolve_path
from nab_provider.index.config import IndexConfig, SimpleSerialization
from nab_provider.sources.archive import ArchiveRequest, ArchiveRequestError
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.subdirectory import subdirectory_escapes
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy, known_vcs_schemes
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

from ..errors import SourceConfigError
from .scalars import parse_enum, parse_optional_bool, parse_string_list

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence
    from pathlib import Path


_NAME_URL_KEYS = frozenset({"name", "url"})


class _NameUrlTable(NamedTuple):
    """One checked entry of a ``name``/``url`` array of tables.

    ``table`` is the raw entry, for a caller that reads further keys.  The
    ordinal is ``position`` because ``index`` would shadow ``tuple.index``.
    """

    position: int
    name: str
    url: str
    table: Mapping[str, object]


def _iter_name_url_tables(
    where: str, value: object, *, keys: frozenset[str] = _NAME_URL_KEYS
) -> Iterator[_NameUrlTable]:
    """Yield each entry of a ``name``/``url`` array of tables, rejecting bad ones.

    Lazy, so a caller's own check on an entry runs before the next is checked.
    """
    if not isinstance(value, list):
        msg = f"{where} must be an array of tables, got {type(value).__name__}"
        raise SourceConfigError(msg)

    for i, entry in enumerate(value):
        if not isinstance(entry, dict):
            msg = f"{where}[{i}] must be a table, got {type(entry).__name__}"
            raise SourceConfigError(msg)

        unknown = sorted(set(entry) - keys)
        if unknown:
            msg = (
                f"{where}[{i}] has unknown keys: {unknown!r}; expected {sorted(keys)!r}"
            )
            raise SourceConfigError(msg)

        try:
            name = entry["name"]
            url = entry["url"]
        except KeyError as missing:
            msg = f"{where}[{i}] missing required key {missing!s}"
            raise SourceConfigError(msg) from None

        if not isinstance(name, str) or not isinstance(url, str):
            msg = f"{where}[{i}] name and url must be strings"
            raise SourceConfigError(msg)

        yield _NameUrlTable(position=i, name=name, url=url, table=entry)


_INDEX_KEYS = frozenset({"name", "url", "serialization"})


def parse_indexes(value: object, where: str) -> tuple[IndexConfig, ...]:
    """Read one file's ``indexes`` array of tables, names checked for uniqueness."""
    out: list[IndexConfig] = []
    for entry in _iter_name_url_tables(where, value, keys=_INDEX_KEYS):
        if "serialization" in entry.table and is_file_url(entry.url):
            msg = (
                f"{where}[{entry.position}].serialization is not settable on a"
                " file:// index: a local index is read from disk with no"
                " Accept negotiation, so the pin would do nothing."
                f"  Drop it from index {entry.name!r}."
            )
            raise SourceConfigError(msg)

        serialization = parse_enum(
            entry.table.get("serialization"),
            f"{where}[{entry.position}].serialization",
            SimpleSerialization,
            SimpleSerialization.NEGOTIATE,
        )
        out.append(
            IndexConfig(name=entry.name, url=entry.url, serialization=serialization)
        )

    if not out:
        msg = f"{where} must contain at least one entry when present"
        raise SourceConfigError(msg)

    _check_index_name_uniqueness(out)
    return tuple(out)


def _check_index_name_uniqueness(indexes: Sequence[IndexConfig]) -> None:
    """Reject two indexes declared with the same name."""
    seen: set[str] = set()
    for index in indexes:
        if index.name in seen:
            msg = f"duplicate index name: {index.name!r}"
            raise SourceConfigError(msg)
        seen.add(index.name)


def parse_vcs(value: object, where: str) -> VcsConfig:
    """Read ``[tool.nab.vcs]`` into the policy VCS sources are admitted under."""
    if not isinstance(value, dict):
        msg = f"{where} must be a table, got {type(value).__name__}"
        raise SourceConfigError(msg)
    allowed = sorted({"policy", "allowed-schemes", "allowed-repos", "require-pin"})
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        msg = f"{where} has unknown keys: {unknown!r}; expected {allowed!r}"
        raise SourceConfigError(msg)

    policy = parse_enum(
        value.get("policy"), f"{where}.policy", VcsPolicy, VcsPolicy.DECLARED
    )
    allowed_schemes = parse_string_list(
        value.get("allowed-schemes", []), f"{where}.allowed-schemes"
    )
    unknown_schemes = sorted(set(allowed_schemes) - known_vcs_schemes())
    if unknown_schemes:
        msg = (
            f"{where}.allowed-schemes has unknown entries: {unknown_schemes!r};"
            " nab recognises"
            f" {sorted(known_vcs_schemes())!r}"
        )
        raise SourceConfigError(msg)

    allowed_repos = parse_string_list(
        value.get("allowed-repos", []), f"{where}.allowed-repos"
    )
    for i, repo in enumerate(allowed_repos):
        _validate_allowed_repo(repo, f"{where}.allowed-repos[{i}]")
    require_pin_raw = value.get("require-pin", True)
    if not isinstance(require_pin_raw, bool):
        msg = (
            f"{where}.require-pin must be a boolean,"
            f" got {type(require_pin_raw).__name__}"
        )
        raise SourceConfigError(msg)

    return VcsConfig(
        policy=policy,
        allowed_schemes=frozenset(allowed_schemes),
        allowed_repos=tuple(allowed_repos),
        require_pin=require_pin_raw,
    )


def _validate_allowed_repo(repo: str, where: str) -> None:
    """Reject an ``allowed-repos`` entry whose authority does not parse.

    :func:`urlsplit` raises ValueError on an authority it cannot parse,
    such as an unterminated IPv6 bracket.
    """
    try:
        urlsplit(repo)
    except ValueError:
        msg = f"{where} does not parse as a repository URL"
        raise SourceConfigError(msg) from None


def _validate_source_name(where: str, index: int, name: str) -> None:
    """Reject a declared source ``name`` that is not a valid package name.

    A source is matched to a requirement by canonical name, so a name
    that is not a package name can never match one.
    """
    try:
        canonicalize_name(name, validate=True)
    except InvalidName as exc:
        msg = f"{where}[{index}] name {name!r} is not a valid package name"
        raise SourceConfigError(msg) from exc


_LOCAL_SOURCE_KEYS = frozenset(
    {"name", "path", "editable", "subdirectory", "cache-built-metadata"}
)


def _parse_local_source(
    entry: object, where: str, i: int, *, pyproject_dir: Path
) -> LocalSource:
    if not isinstance(entry, dict):
        msg = f"{where}[{i}] must be a table, got {type(entry).__name__}"
        raise SourceConfigError(msg)

    unknown = sorted(set(entry) - _LOCAL_SOURCE_KEYS)
    if unknown:
        msg = (
            f"{where}[{i}] has unknown keys: {unknown!r};"
            f" expected {sorted(_LOCAL_SOURCE_KEYS)!r}"
        )
        raise SourceConfigError(msg)

    try:
        name = entry["name"]
        path_value = entry["path"]
    except KeyError as missing:
        msg = f"{where}[{i}] missing required key {missing!s}"
        raise SourceConfigError(msg) from None
    if not isinstance(name, str) or not isinstance(path_value, str):
        msg = f"{where}[{i}] name and path must be strings"
        raise SourceConfigError(msg)

    _validate_source_name(where, i, name)

    editable = entry.get("editable", False)
    if not isinstance(editable, bool):
        msg = f"{where}[{i}] editable must be a boolean"
        raise SourceConfigError(msg)

    subdirectory = entry.get("subdirectory")
    if subdirectory is not None and not isinstance(subdirectory, str):
        msg = f"{where}[{i}] subdirectory must be a string"
        raise SourceConfigError(msg)
    if subdirectory is not None and subdirectory_escapes(subdirectory):
        msg = f"{where}[{i}] subdirectory {subdirectory!r} escapes the source tree"
        raise SourceConfigError(msg)

    resolved = resolve_path(pyproject_dir, path_value)
    if resolved is None:
        msg = f"{where}[{i}] path {path_value!r} is not a usable filesystem path"
        raise SourceConfigError(msg)

    return LocalSource(
        name=name,
        path=str(resolved),
        editable=editable,
        subdirectory=subdirectory,
        cache_built_metadata=parse_optional_bool(
            f"{where}[{i}].cache-built-metadata",
            entry.get("cache-built-metadata"),
            default=False,
        ),
    )


def parse_local_sources(
    value: object, where: str, *, pyproject_dir: Path
) -> tuple[LocalSource, ...]:
    """Read ``local-sources``, resolving each path against ``pyproject_dir``."""
    if not isinstance(value, list):
        msg = f"{where} must be an array of tables, got {type(value).__name__}"
        raise SourceConfigError(msg)

    return tuple(
        _parse_local_source(entry, where, i, pyproject_dir=pyproject_dir)
        for i, entry in enumerate(value)
    )


_REMOTE_SOURCE_KEYS = _NAME_URL_KEYS | {"cache-built-metadata"}


def _source_build_cache(entry: _NameUrlTable, where: str) -> bool:
    return parse_optional_bool(
        f"{where}[{entry.position}].cache-built-metadata",
        entry.table.get("cache-built-metadata"),
        default=False,
    )


def parse_vcs_sources(value: object, where: str) -> tuple[VcsSource, ...]:
    """Read ``vcs-sources``, one name and url per table."""
    out: list[VcsSource] = []
    for entry in _iter_name_url_tables(where, value, keys=_REMOTE_SOURCE_KEYS):
        _validate_source_name(where, entry.position, entry.name)
        out.append(
            VcsSource(
                name=entry.name,
                url=entry.url,
                cache_built_metadata=_source_build_cache(entry, where),
            )
        )
    return tuple(out)


def parse_archive_sources(value: object, where: str) -> tuple[ArchiveSource, ...]:
    """Read ``archive-sources``, one name and url per table, each url validated."""
    out: list[ArchiveSource] = []
    for entry in _iter_name_url_tables(where, value, keys=_REMOTE_SOURCE_KEYS):
        _validate_source_name(where, entry.position, entry.name)
        _validate_archive_url(where, entry.position, entry.url)
        out.append(
            ArchiveSource(
                name=entry.name,
                url=entry.url,
                cache_built_metadata=_source_build_cache(entry, where),
            )
        )
    return tuple(out)


def _validate_archive_url(where: str, index: int, url: str) -> None:
    """Reject an archive URL that is malformed, has no hash, or is not a .tar.gz.

    PEP 751 ``packages.archive.hashes`` is required, so nab requires the
    hash in the URL fragment and verifies the download against it.  Only
    ``.tar.gz`` source archives are supported today; wheels and zips are
    refused loudly rather than mis-handled.  :func:`urlsplit` raises
    ValueError on an authority it cannot parse, such as an unterminated
    IPv6 bracket, so that surfaces as a ConfigError here too.
    """
    try:
        request = ArchiveRequest.parse(url)
    except ArchiveRequestError as exc:
        msg = f"{where}[{index}] url: {exc}"
        raise SourceConfigError(msg) from exc

    if not request.has_usable_hash:
        report = DiagnosticMessage(
            (f"{where}[{index}] url {url!r} has no hash"),
            suggestions=(
                Suggestion(
                    "add a '#sha256=<hex>' fragment (PEP 751 requires an archive hash)"
                ),
            ),
        )
        raise SourceConfigError(report)

    try:
        path = urlsplit(request.url).path
    except ValueError as exc:
        msg = f"{where}[{index}] url {url!r} does not parse: {exc}"
        raise SourceConfigError(msg) from exc

    if not path.endswith(".tar.gz"):
        msg = (
            f"{where}[{index}] url {url!r} is not a .tar.gz archive;"
            " only .tar.gz source archives are supported"
        )
        raise SourceConfigError(msg)
