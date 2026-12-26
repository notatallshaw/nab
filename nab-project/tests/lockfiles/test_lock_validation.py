"""Producer evidence preserves dependency semantics without changing installation."""

from __future__ import annotations

import hashlib
import json
import sys
from datetime import date, datetime, time, timezone
from functools import partial
from pathlib import Path

import pytest
from packaging.pylock import Pylock
from packaging.ranges import VersionRange
from packaging.specifiers import SpecifierSet
from packaging.tags import Tag
from packaging.version import Version

from nab_candidates.records import Record
from nab_project import toml_io
from nab_project._compat import override
from nab_project.conflicts import ConflictKind, ConflictMember, ConflictSet
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.evidence import (
    _POLICY_DEFAULTS,
    _RECORD_DEFAULTS,
    _value,
    content_digest,
    make_validation_record,
    selection_inputs_digest,
    snapshot_inputs,
    validation_digest,
)
from nab_project.lockfile.pylock import build_pylock, render_lock
from nab_project.project_input.document import InputFormat
from nab_project.project_input.pyproject import InvalidProjectTableError
from nab_project.resolve import build_lock_input, resolve_with_coordinator
from nab_provider.index.config import IndexConfig
from nab_provider.overrides import IndexOverride, PackageOverride
from nab_provider.policy import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    MetadataPolicy,
    ResolutionStrategy,
)
from nab_provider.requirements.pep508 import parse_requirement
from nab_provider.sources.model import ArchiveSource, LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.targets.environment import marker_environment
from nab_provider.targets.matrix import (
    Matrix,
    MatrixInclude,
)
from nab_provider.targets.model import (
    ResolveTarget,
)
from nab_provider.targets.tags import PlatformSpec
from nab_provider.testing import make_metadata, make_wheel
from nab_test_support.coordinator import make_coordinator
from nab_test_support.lockfiles import nab_settings, only_table


def _project(tmp_path: Path, text: str = "") -> Path:
    """Write a root whose irrelevant fields can change independently of its requirements."""
    path = tmp_path / "pyproject.toml"
    path.write_text(
        '[project]\nname="app"\nversion="1"\ndependencies=["demo >= 1"]\n' + text
    )
    return path


def _targets() -> list[ResolveTarget]:
    return Matrix(
        python="==3.14",
        platforms=(PlatformSpec("linux_x86_64"),),
        include=(MatrixInclude(free_threaded=True),),
    ).expand()


def _write_input(path: Path, input_format: InputFormat) -> None:
    """Write equivalent dependencies in either supported input format."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if input_format is InputFormat.PROJECT:
        _project(path.parent)
    else:
        path.write_text(
            '# /// script\n# dependencies=["demo>=1"]\n# ///\n', encoding="utf-8"
        )


def test_validation_schema_accounts_for_resolution_fields() -> None:
    # Roots, bounds, search preferences and workspace policy have separate rules.
    assert set(ResolveInputs.__match_args__) - set(_POLICY_DEFAULTS) == {
        "constraints",
        "resolution",
        "decision_order",
        "workspace_root_members",
        "workspace_version_overrides",
    }

    derived: dict[type[Record | IndexConfig], set[str]] = {
        LocalSource: {"workspace_member_path"},
        PackageOverride: {"name_keyed", "source_label", "version_range"},
    }
    for model, fields in _RECORD_DEFAULTS.items():
        assert set(fields) | derived.get(model, set()) == set(model.__match_args__)


def test_adding_a_defaulted_field_preserves_existing_hashes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _project(tmp_path)
    targets = _targets()
    archive = "https://example.org/demo.tar.gz"
    original = ResolveInputs(archive_sources=(ArchiveSource("demo", archive),))

    # These schemas represent the release before metadata caching was an option.
    with monkeypatch.context() as previous:
        previous.delitem(_POLICY_DEFAULTS, "cache_built_metadata")
        previous.delitem(_RECORD_DEFAULTS[ArchiveSource], "cache_built_metadata")
        before = make_validation_record({}, snapshot_inputs(path, original, targets))

    assert (
        make_validation_record({}, snapshot_inputs(path, original, targets)) == before
    )

    for enabled in (
        original.replace(cache_built_metadata=True),
        original.replace(
            archive_sources=(ArchiveSource("demo", archive, cache_built_metadata=True),)
        ),
    ):
        record = make_validation_record({}, snapshot_inputs(path, enabled, targets))
        assert record["all-inputs-sha256"] != before["all-inputs-sha256"]
        assert record["selection-inputs-sha256"] != before["selection-inputs-sha256"]


def test_explicit_false_override_changes_the_policy_hash(tmp_path: Path) -> None:
    path = _project(tmp_path)
    targets = _targets()
    inherited = ResolveInputs(
        cache_built_metadata=True, index_overrides={"pypi": IndexOverride()}
    )
    disabled = inherited.replace(
        index_overrides={"pypi": IndexOverride(cache_built_metadata=False)}
    )

    before = snapshot_inputs(path, inherited, targets)
    after = snapshot_inputs(path, disabled, targets)

    assert before["policy-sha256"] != after["policy-sha256"]


@pytest.mark.parametrize(
    ("configured", "all_inputs", "selection"),
    [
        pytest.param(
            False,
            "b163c34b50afd65e5ac8291293307c375a9d40235ceb4d63a47b12dc590a6b2a",
            "b9bd9eca84b2afd40edbc12763015aae81e7d9f8d67e80ac67c5a407de2a9ee3",
            id="default",
        ),
        pytest.param(
            True,
            "b5e5af1ed8ce6fd70468a2928d27c7a263cc7457d11302de56b600b4272dccf6",
            "107f771c6913775ed1a9f9802294c2436b47404ec0c19438a6cdb534f7f208e7",
            id="configured",
        ),
    ],
)
def test_version_one_input_hashes(
    tmp_path: Path, configured: bool, all_inputs: str, selection: str
) -> None:
    path = _project(tmp_path)
    inputs = ResolveInputs()
    if configured:
        inputs = ResolveInputs(
            archive_sources=(ArchiveSource("archive", "https://example.org/a.zip"),),
            conflicts=(
                ConflictSet(
                    (
                        ConflictMember(ConflictKind.EXTRA, "dev"),
                        ConflictMember(ConflictKind.GROUP, "docs"),
                    )
                ),
            ),
            index_overrides={"pypi": IndexOverride(allow_zip_sdists=True)},
            local_sources=(LocalSource("app", str(tmp_path)),),
            package_overrides=(
                PackageOverride(
                    requirement=parse_requirement("demo"),
                    name="demo",
                    version_range=VersionRange.full(),
                    dependencies=(),
                ),
            ),
            vcs_sources=(VcsSource("vcs", "git+https://example.org/vcs"),),
        )

    record = make_validation_record({}, snapshot_inputs(path, inputs, _targets()))

    assert record["version"] == 1
    assert record["all-inputs-sha256"] == all_inputs
    assert record["selection-inputs-sha256"] == selection


def test_workspace_hints_keep_strict_validation_inputs(tmp_path: Path) -> None:
    root = _project(tmp_path)
    member = tmp_path / "packages" / "demo"
    member.mkdir(parents=True)
    (member / "pyproject.toml").write_text(
        '[project]\nname="demo"\nversion="1"\n', encoding="utf-8"
    )

    targets = _targets()
    source = LocalSource("demo", str(member), editable=True)
    before = snapshot_inputs(root, ResolveInputs(local_sources=(source,)), targets)
    discovered = LocalSource(
        "demo", str(member), editable=True, workspace_member_path="packages/demo"
    )
    strict = ResolveInputs(
        local_sources=(discovered,), workspace_version_overrides=frozenset()
    )

    assert snapshot_inputs(root, strict, targets) == before
    assert (
        snapshot_inputs(
            root,
            strict.replace(workspace_version_overrides=frozenset({"demo"})),
            targets,
        )
        != before
    )

    relaxed = LocalSource(
        "demo",
        str(member),
        editable=True,
        workspace_member_path="packages/demo",
        workspace_version_overrides=frozenset({"demo"}),
    )
    assert (
        snapshot_inputs(root, strict.replace(local_sources=(relaxed,)), targets)
        != before
    )


@pytest.mark.parametrize("input_format", [InputFormat.PROJECT, InputFormat.SCRIPT])
def test_input_symlink_retargeting_preserves_changed_index_identity(
    tmp_path: Path, input_format: InputFormat
) -> None:
    filename = "pyproject.toml" if input_format is InputFormat.PROJECT else "app.py"
    link = tmp_path / filename
    targets = _targets()
    snapshots = []

    for profile_name in ("first", "second"):
        profile = tmp_path / profile_name
        source = profile / filename
        _write_input(source, input_format)
        wheels = profile / "wheels"
        wheels.mkdir()

        if link.is_symlink():
            link.unlink()
        link.symlink_to(source)

        inputs = ResolveInputs(indexes=(IndexConfig("local", wheels.as_uri()),))
        snapshots.append(
            snapshot_inputs(link, inputs, targets, input_format=input_format)
        )

    assert validation_digest(snapshots[0]) != validation_digest(snapshots[1])
    assert selection_inputs_digest(snapshots[0]) != selection_inputs_digest(
        snapshots[1]
    )


@pytest.mark.parametrize("input_format", [InputFormat.PROJECT, InputFormat.SCRIPT])
def test_symlinked_input_sources_remain_portable_with_the_declaring_directory(
    tmp_path: Path, input_format: InputFormat
) -> None:
    filename = "pyproject.toml" if input_format is InputFormat.PROJECT else "app.py"
    targets = _targets()
    snapshots = []

    for tree_name in ("original", "relocated"):
        root = tmp_path / tree_name
        source = root / "profile" / filename
        _write_input(source, input_format)

        link = root / filename
        link.symlink_to(Path("profile") / filename)

        wheels = source.parent / "wheels"
        wheels.mkdir()
        inputs = ResolveInputs(indexes=(IndexConfig("local", wheels.as_uri()),))
        snapshot = snapshot_inputs(link, inputs, targets, input_format=input_format)
        snapshots.append(snapshot)

        alias = tmp_path / (tree_name + "-alias")
        alias.symlink_to(root, target_is_directory=True)
        assert (
            snapshot_inputs(
                alias / filename, inputs, targets, input_format=input_format
            )
            == snapshot
        )

    assert validation_digest(snapshots[0]) == validation_digest(snapshots[1])
    assert selection_inputs_digest(snapshots[0]) == selection_inputs_digest(
        snapshots[1]
    )


def test_input_snapshot_ignores_formatting_and_search_preferences(
    tmp_path: Path,
) -> None:
    path = _project(tmp_path)
    first = snapshot_inputs(path, ResolveInputs(), _targets())
    path.write_text(
        '[project]\nname = "app"\nversion = "2"\ndescription="updated"\n# comment\ndependencies = [ "Demo>=1" ]\n'
    )
    second = snapshot_inputs(
        path,
        ResolveInputs(
            decision_order=DecisionOrder.ARRIVAL, resolution=ResolutionStrategy.LOWEST
        ),
        _targets(),
    )

    assert first == second

    path.write_text(path.read_text().replace("Demo>=1", "Demo>=2"))

    assert snapshot_inputs(path, ResolveInputs(), _targets()) != first


def test_workspace_root_snapshot_captures_a_members_build_system(
    tmp_path: Path,
) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text("[dependency-groups]\n", encoding="utf-8")
    member = tmp_path / "member"
    member.mkdir()
    member_path = member / "pyproject.toml"
    project = '[project]\nname="member"\nversion="1"\n'
    member_path.write_text(project, encoding="utf-8")
    inputs = ResolveInputs(
        local_sources=(LocalSource("member", str(member), editable=True),),
        workspace_root_members=("member",),
    )

    virtual = snapshot_inputs(path, inputs, _targets())
    member_path.write_text(
        project + "\n[build-system]\nrequires=[]\n", encoding="utf-8"
    )
    editable = snapshot_inputs(path, inputs, _targets())

    assert virtual["roots"]["base"] == editable["roots"]["base"] == ["member"]
    assert virtual != editable


def test_declared_default_keeps_the_fingerprint_without_vcs_sources(
    tmp_path: Path,
) -> None:
    path = _project(tmp_path)
    targets = _targets()
    previous = snapshot_inputs(
        path, ResolveInputs(vcs=VcsConfig(policy=VcsPolicy.BLOCK)), targets
    )
    declared = snapshot_inputs(path, ResolveInputs(), targets)
    allowed = snapshot_inputs(
        path, ResolveInputs(vcs=VcsConfig(policy=VcsPolicy.ALLOW)), targets
    )

    assert declared == previous
    assert allowed["policy-sha256"] != declared["policy-sha256"]


@pytest.mark.parametrize(
    "fragment", ["", "#sha256=" + "a" * 64 + "&subdirectory=first"]
)
def test_file_archive_fingerprints_are_portable(fragment: str) -> None:
    snapshots = []
    for name in ("original", "relocated"):
        directory = Path("/" + name)
        url = f"file:///{name}/source%20archive.tar.gz{fragment}"
        snapshots.append(_value(ArchiveSource("demo", url), directory))

    assert validation_digest(snapshots[0]) == validation_digest(snapshots[1])


@pytest.mark.parametrize(
    ("name", "url"),
    [("ordinary index", "file:ordinary%20index"), ("index-é", "file:index-%C3%A9")],
)
def test_file_index_urls_keep_path_escaping(
    tmp_path: Path, name: str, url: str
) -> None:
    index = IndexConfig("local", (tmp_path / name).as_uri())

    assert _value(index, tmp_path) == {"name": "local", "url": url}


def test_file_requirement_with_spaces_can_be_fingerprinted(tmp_path: Path) -> None:
    path = _project(tmp_path)
    archive = tmp_path / "my files" / "demo.whl"
    path.write_text(path.read_text().replace("demo >= 1", f"demo @ {archive.as_uri()}"))
    snapshot = snapshot_inputs(path, ResolveInputs(), _targets())

    assert snapshot["roots"]["base"] == ["demo @ file:my%20files/demo.whl"]
    expected = {key: value for key, value in snapshot.items() if key != "constraints"}
    assert selection_inputs_digest(snapshot) == validation_digest(expected)


def test_groups_extras_build_inputs_and_constraints_are_normalized(
    tmp_path: Path,
) -> None:
    path = _project(
        tmp_path,
        '[project.optional-dependencies]\nfeature=["Extra_Pkg>=2"]\n[dependency-groups]\nchecks=["Tool_Pkg>=3"]\ndev=[{include-group="checks"}]\n[build-system]\nrequires=["hatchling"]\n',
    )
    inputs = ResolveInputs(
        default_groups=("dev",),
        base_group="runtime",
        build_group="build",
        constraints=("DEMO<3",),
    )
    snapshot = snapshot_inputs(
        path, inputs, _targets(), extras=["feature"], exclude=frozenset({"app"})
    )
    assert snapshot["roots"] == {
        "base": ["demo>=1"],
        "extra:feature": ["extra-pkg>=2"],
        "group:dev": ["tool-pkg>=3"],
        "build": ["hatchling"],
    }
    assert snapshot["constraints"] == ["demo<3"]
    assert snapshot["excluded"] == ["app"]
    built = snapshot_inputs(path, inputs, _targets(), build_requirements=True)
    assert built["roots"] == {"build": ["hatchling"]}


def test_local_metadata_is_read_fresh_and_credentials_are_removed(
    tmp_path: Path,
) -> None:
    path = _project(tmp_path)
    source = tmp_path / "local"
    source.mkdir()
    local = _project(source)
    inputs = ResolveInputs(
        local_sources=(LocalSource("local", str(source)),),
        indexes=(IndexConfig("private", "https://user:secret@example.com/simple"),),
    )

    first = snapshot_inputs(path, inputs, _targets())
    assert "secret" not in json.dumps(first)

    local.write_text(local.read_text().replace("demo >= 1", "demo >= 2"))
    assert snapshot_inputs(path, inputs, _targets()) != first

    local.unlink()
    missing = snapshot_inputs(path, inputs, _targets())
    assert missing["local"]["local"].get("dynamic") == ["metadata"]


@pytest.mark.parametrize(
    "inputs",
    [
        ResolveInputs(metadata_policy=MetadataPolicy.PREFER_WHEEL),
        ResolveInputs(cache_built_metadata=True),
    ],
    ids=["metadata-policy", "cache-built-metadata"],
)
def test_policy_changes_the_selection_fingerprint(
    tmp_path: Path, inputs: ResolveInputs
) -> None:
    path = _project(tmp_path)
    first = snapshot_inputs(path, ResolveInputs(), _targets())
    second = snapshot_inputs(path, inputs, _targets())

    assert selection_inputs_digest(first) != selection_inputs_digest(second)


def test_dynamic_local_metadata_does_not_claim_static_inputs(tmp_path: Path) -> None:
    path = _project(tmp_path)
    source = tmp_path / "local"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname="local"\ndynamic=["version","dependencies"]\n'
    )
    result = snapshot_inputs(
        path,
        ResolveInputs(
            local_sources=(LocalSource("local", str(tmp_path), subdirectory="local"),)
        ),
        _targets(),
    )
    assert result["local"]["local"].get("dynamic") == ["dependencies", "version"]


def test_real_target_metadata_roundtrips_without_affecting_selection(
    tmp_path: Path,
) -> None:
    path = _project(tmp_path)
    targets = _targets()
    wheel = make_wheel("1", package="demo", hashes=(("sha256", "a" * 64),))
    port = make_coordinator(
        listings={"demo": [wheel]}, metadata_text=make_metadata("demo", "1")
    )
    result = resolve_with_coordinator(
        port,
        targets,
        [parse_requirement("demo>=1")],
    )
    assert result.success
    lock_input = build_lock_input(result)
    lock_input.validation_inputs = snapshot_inputs(path, ResolveInputs(), targets)
    document = toml_io.loads(render_lock(lock_input, lock_dir=tmp_path))
    record = nab_settings(document, "validation")

    assert record["version"] == 1
    assert record["contents-sha256"] == content_digest(document)
    assert set(record) == {
        "version",
        "all-inputs-sha256",
        "selection-inputs-sha256",
        "contents-sha256",
    }
    assert record["all-inputs-sha256"] == validation_digest(
        lock_input.validation_inputs
    )
    assert record["selection-inputs-sha256"] == selection_inputs_digest(
        lock_input.validation_inputs
    )

    parsed = Pylock.from_dict(document)
    parsed.validate()
    original = build_pylock(lock_input)
    for target in targets:
        environment = marker_environment(target.marker_env)
        actual = parsed.select(environment=environment, tags=target.tags.ordered)
        expected = original.select(environment=environment, tags=target.tags.ordered)
        assert [(pkg.name, pkg.version, dist) for pkg, dist in actual] == [
            (pkg.name, pkg.version, dist) for pkg, dist in expected
        ]

    before = record["contents-sha256"]
    only_table(document, "packages")["version"] = "2"
    assert content_digest(document) != before


@pytest.mark.parametrize(
    "value",
    [
        None,
        True,
        3,
        2.5,
        "plain",
        Path("/tmp/example"),
        Version("1"),
        SpecifierSet(">=1"),
        datetime(2026, 1, 1, tzinfo=timezone.utc),
        {"set": frozenset({"b", "a"})},
        parse_requirement("Demo @ https://user:secret@example.com/demo.whl"),
        "Demo @ https://user:secret@example.com/demo.whl",
        "https://example.com/unchanged",
        "file:///tmp/archive.whl",
        "file://localhost/tmp/archive.whl",
    ],
)
def test_known_input_types_are_serializable(value: object, tmp_path: Path) -> None:
    result = _value(value, tmp_path)
    encoded = json.dumps(result)
    assert "secret" not in encoded


@pytest.mark.parametrize(
    "value",
    [
        BuildPolicy.NEVER,
        DecisionOrder.STABLE,
        DistPolicy.WHEEL_ONLY,
        MetadataPolicy.PREFER_WHEEL,
    ],
)
def test_policy_values_are_encoded_as_plain_strings(
    value: BuildPolicy | DecisionOrder | DistPolicy | MetadataPolicy, tmp_path: Path
) -> None:
    encoded = _value(value, tmp_path)
    assert type(encoded) is str
    assert encoded == value.value


def test_scalar_subclass_urls_are_still_normalized(tmp_path: Path) -> None:
    class Text(str):
        __slots__ = ()

    text = Text("Demo @ https://user:secret@example.invalid/demo.whl")
    assert _value(text, tmp_path) == "demo @ https://example.invalid/demo.whl"


def test_scalar_subclass_without_url_is_retained(tmp_path: Path) -> None:
    class Text(str):
        __slots__ = ()

    text = Text("value")
    assert _value(text, tmp_path) is text


@pytest.mark.parametrize("authority", ["", "localhost", "LOCALHOST"])
@pytest.mark.parametrize("suffix", ["", "?download=1", "#fragment", "?x=1#fragment"])
def test_local_file_urls_normalize_filesystem_paths(
    tmp_path: Path, authority: str, suffix: str
) -> None:
    """Local paths normalize without dropping their URL selectors."""
    path = tmp_path / "local" / "wheels"
    url = path.as_uri().replace("file://", f"file://{authority}", 1) + suffix
    assert _value(url, tmp_path) == f"file:local/wheels{suffix}"


def test_file_url_remote_authority_remains_a_url(tmp_path: Path) -> None:
    """Remote authorities retain their existing URL representation."""
    url = "file://server/share/wheels?x=1#fragment"
    assert _value(url, tmp_path) == url


def test_nested_mapping_order_does_not_change_fingerprints(tmp_path: Path) -> None:
    first = {"z": {"b": 2, "a": 1}, "a": [{"d": 4, "c": 3}]}
    second = {"a": [{"c": 3, "d": 4}], "z": {"a": 1, "b": 2}}
    assert validation_digest(_value(first, tmp_path)) == validation_digest(
        _value(second, tmp_path)
    )


@pytest.mark.parametrize("microsecond", [0, 1, 123456])
def test_content_datetime_fingerprint_is_reproducible(microsecond: int) -> None:
    timestamp = datetime(2026, 1, 2, 3, 4, 5, microsecond, tzinfo=timezone.utc)
    document = {"packages": [{"upload-time": timestamp}]}
    expected_json = json.dumps(
        {"packages": [{"upload-time": timestamp.isoformat()}]},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    assert (
        content_digest(document) == hashlib.sha256(expected_json.encode()).hexdigest()
    )
    for separator in (" ", "T"):
        text = f"[[packages]]\nupload-time = {timestamp.isoformat(sep=separator)}\n"
        assert content_digest(toml_io.loads(text)) == content_digest(document)


def test_datetime_fingerprint_does_not_depend_on_display_overrides() -> None:
    class DisplayDatetime(datetime):
        __slots__ = ()

        @override
        def __str__(self) -> str:
            return "custom display"

        @override
        def isoformat(self, sep: str = "T", timespec: str = "auto") -> str:
            return "custom display"

    timestamp = datetime(2026, 1, 2, tzinfo=timezone.utc)
    display = DisplayDatetime(2026, 1, 2, tzinfo=timezone.utc)

    assert content_digest({"timestamp": display}) == content_digest(
        {"timestamp": timestamp}
    )


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (date(2026, 1, 2), "2026-01-02"),
        (time(3, 4, 5), "03:04:05"),
    ],
)
def test_other_toml_scalar_fingerprints_keep_their_text(
    value: date | time, text: str
) -> None:
    encoded = json.dumps({"value": text}, separators=(",", ":")).encode()
    assert content_digest({"value": value}) == hashlib.sha256(encoded).hexdigest()


def test_override_records_keep_semantic_fields(tmp_path: Path) -> None:
    rule = PackageOverride(
        requirement=parse_requirement("demo"),
        name="demo",
        version_range=VersionRange.full(),
        dependencies=(parse_requirement("dep>=2"),),
    )

    assert _value(rule, tmp_path) == {
        "requirement": "demo",
        "name": "demo",
        "dependencies": ["dep>=2"],
    }


def test_unknown_input_type_is_not_silently_stringified(tmp_path: Path) -> None:
    with pytest.raises(TypeError, match="unsupported validation input type"):
        _value(object(), tmp_path)


@pytest.mark.parametrize(
    ("document", "field"),
    [
        ('project="invalid"', "[project]"),
        (
            '[project]\noptional-dependencies="invalid"',
            "[project.optional-dependencies]",
        ),
    ],
)
def test_local_metadata_requires_project_tables(
    tmp_path: Path, document: str, field: str
) -> None:
    source = tmp_path / "local"
    source.mkdir()
    metadata = _project(source)
    metadata.write_text(document, encoding="utf-8")
    root = _project(tmp_path)
    with pytest.raises(InvalidProjectTableError) as caught:
        snapshot_inputs(
            root,
            ResolveInputs(local_sources=(LocalSource("app", str(source)),)),
            _targets(),
        )
    assert str(caught.value) == f"{metadata}: {field} must be a table"


def test_legacy_local_metadata_requires_backend_validation(tmp_path: Path) -> None:
    root = _project(tmp_path)
    local = tmp_path / "legacy"
    local.mkdir()
    (local / "pyproject.toml").write_text('[build-system]\nrequires=["setuptools"]\n')
    inputs = ResolveInputs(local_sources=(LocalSource("legacy", str(local)),))
    current = snapshot_inputs(root, inputs, _targets())
    assert current["local"]["legacy"].get("dynamic") == ["metadata"]


def test_cross_drive_sources_retain_their_absolute_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_relative_path(path: Path, base: Path) -> str:
        raise ValueError("different drives")

    monkeypatch.setattr(
        "nab_project.lockfile.evidence.os.path.relpath", no_relative_path
    )

    assert _value(Path("D:/source"), tmp_path) == "D:/source"
    expected = "file:D:/source" if sys.platform == "win32" else "file:/D:/source"
    assert _value(IndexConfig("local", "file:///D:/source"), tmp_path) == {
        "name": "local",
        "url": expected,
    }


def test_workspace_root_without_project_can_record_groups(tmp_path: Path) -> None:
    path = tmp_path / "pyproject.toml"
    path.write_text('[dependency-groups]\ndev=["pytest>=9"]\n')
    snapshot = snapshot_inputs(path, ResolveInputs(), _targets(), groups=["dev"])
    assert snapshot["roots"] == {"base": [], "group:dev": ["pytest>=9"]}


def test_selection_inputs_fingerprint_allows_only_bounds_and_local_versions(
    tmp_path: Path,
) -> None:
    path = _project(tmp_path)
    local = tmp_path / "local"
    local.mkdir()
    metadata = _project(
        local, '[project.optional-dependencies]\nfeature=["other>=1"]\n'
    )
    inputs = ResolveInputs(local_sources=(LocalSource("app", str(local)),))
    original = snapshot_inputs(path, inputs, _targets())
    path.write_text(path.read_text().replace("demo >= 1", "demo<4"))
    metadata.write_text(
        metadata.read_text()
        .replace('version="1"', 'version="2"')
        .replace("demo >= 1", "demo<5")
        .replace("other>=1", "other<3")
    )
    changed = snapshot_inputs(path, inputs, _targets())
    assert validation_digest(original) != validation_digest(changed)
    assert selection_inputs_digest(original) == selection_inputs_digest(changed)
    constrained = snapshot_inputs(
        path, inputs.replace(constraints=("demo<3",)), _targets()
    )
    assert selection_inputs_digest(original) == selection_inputs_digest(constrained)

    metadata.write_text(metadata.read_text().replace("other<3", "new[extra]"))
    assert selection_inputs_digest(original) != selection_inputs_digest(
        snapshot_inputs(path, inputs, _targets())
    )


@pytest.mark.parametrize(
    "requirement",
    [
        "new",
        "demo[feature]>=1",
        'demo>=1; python_version < "3.15"',
        "demo @ https://example.com/demo.whl",
    ],
)
def test_selection_inputs_fingerprint_retains_dependency_selection(
    tmp_path: Path, requirement: str
) -> None:
    path = _project(tmp_path)
    original = snapshot_inputs(path, ResolveInputs(), _targets())
    path.write_text(
        '[project]\nname="app"\nversion="1"\ndependencies='
        + json.dumps([requirement])
        + "\n"
    )
    assert selection_inputs_digest(original) != selection_inputs_digest(
        snapshot_inputs(path, ResolveInputs(), _targets())
    )


def test_selection_inputs_fingerprint_retains_targets_sources_and_policy(
    tmp_path: Path,
) -> None:
    path = _project(tmp_path)
    original = snapshot_inputs(path, ResolveInputs(), _targets())
    digest = selection_inputs_digest(original)

    policy = original.copy()
    policy["policy-sha256"] = "a" * 64
    targets = original.copy()
    targets["targets"] = []
    excluded = original.copy()
    excluded["excluded"] = ["demo"]
    build = original.copy()
    build["build-requirements"] = True

    for changed in (policy, targets, excluded, build):
        assert selection_inputs_digest(changed) != digest


def test_host_build_abi_changes_both_fingerprints(tmp_path: Path) -> None:
    path = _project(tmp_path)
    snapshots = []
    for abi in ("cp314", "cp314t"):
        host_tags = (
            Tag("cp314", abi, "manylinux_2_17_x86_64"),
            Tag("py3", "none", "any"),
        )
        target = ResolveTarget.for_host(tags_source=partial(iter, host_tags))
        snapshots.append(snapshot_inputs(path, ResolveInputs(), [target]))

    assert (
        snapshots[0]["targets"][0]["environment"]
        == snapshots[1]["targets"][0]["environment"]
    )
    assert validation_digest(snapshots[0]) != validation_digest(snapshots[1])
    assert selection_inputs_digest(snapshots[0]) != selection_inputs_digest(
        snapshots[1]
    )


def test_target_traversal_order_does_not_change_fingerprints(tmp_path: Path) -> None:
    path = _project(tmp_path)
    snapshots = [
        snapshot_inputs(
            path,
            ResolveInputs(),
            Matrix(
                python=">=3.13,<3.15",
                platforms=platforms,
                python_order=order,
                free_threaded=threaded,
                include=(MatrixInclude(free_threaded=not threaded),),
            ).expand(),
        )
        for platforms, order, threaded in (
            (
                (PlatformSpec("linux_x86_64"), PlatformSpec("macos_arm64")),
                "asc",
                False,
            ),
            (
                (PlatformSpec("macos_arm64"), PlatformSpec("linux_x86_64")),
                "desc",
                True,
            ),
        )
    ]
    assert validation_digest(snapshots[0]) == validation_digest(snapshots[1])
    assert selection_inputs_digest(snapshots[0]) == selection_inputs_digest(
        snapshots[1]
    )
