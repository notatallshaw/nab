"""Flow tests for the fast-fail tier in ``nab lock --reproduce``.

Each case drives the real CLI against a committed pylock on disk.  Most mock
``nab._resolve.resolve_for_targets``. A disqualifier skips the resolver, while
a fall-through calls it.
The invalid-invocation cases keep the real resolve, to pin the error it
reports when the tier defers.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import tomli
from packaging.version import Version

from nab import _resolve
from nab._commands.lock import _join_command, _quote_for_cmd
from nab.cli import run
from nab_project.lockfile.model import (
    IndexPin,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import ResolveResult, TargetResult
from nab_provider.index.files import WheelFile
from nab_provider.targets.model import ResolveTarget
from nab_test_support import get_int_max_str_digits
from nab_test_support.coordinator import make_coordinator

from .lock_registry import Registry

requires_int_limit = pytest.mark.skipif(
    get_int_max_str_digits() == 0, reason="requires an enabled integer conversion limit"
)

V = Version


def _index_pin(name: str, version: str) -> IndexPin:
    return IndexPin(
        name=name,
        version=version,
        index="pypi",
        sdist=SdistArtifact(
            filename=f"{name}-{version}.tar.gz",
            url=f"https://example.com/{name}-{version}.tar.gz",
            hashes=(("sha256", "b" * 64),),
        ),
        wheels=(
            WheelArtifact(
                filename=f"{name}-{version}-py3-none-any.whl",
                url=f"https://example.com/{name}-{version}-py3-none-any.whl",
                hashes=(("sha256", "a" * 64),),
            ),
        ),
    )


def _result(pins: dict[str, str]) -> ResolveResult:
    target = ResolveTarget.for_host()
    lock = TargetLock(
        target=target,
        pins={name: _index_pin(name, version) for name, version in pins.items()},
    )
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={name: V(version) for name, version in pins.items()},
                lock=lock,
            )
        ],
    )


def _write_pyproject(tmp_path: Path, body: str) -> Path:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(body, encoding="utf-8")
    return pyproject


def _lock_cli(*arguments: str, status: int = 0) -> None:
    """Drive ``nab lock`` the way ``main`` does, asserting how it ended."""
    assert run(("lock", *arguments)) == status


def _write_lock(pyproject: Path, out: Path, result: ResolveResult, *extra: str) -> None:
    with patch("nab._resolve.resolve_for_targets", return_value=result):
        _lock_cli(str(pyproject), "--output", str(out), *extra)


def _locked_mock(result: ResolveResult | None = None) -> MagicMock:
    return MagicMock(
        return_value=result if result is not None else _result({"foo": "1.0"})
    )


def _run_locked(
    pyproject: Path, out: Path, mock: MagicMock, *extra: str, status: int = 0
) -> None:
    with patch("nab._resolve.resolve_for_targets", mock):
        _lock_cli(
            str(pyproject), "--output", str(out), "--reproduce", *extra, status=status
        )


def _run_locked_unmocked(
    pyproject: Path, out: Path, *extra: str, status: int = 0
) -> None:
    """Drive ``--reproduce`` against the real resolve, to pin what it reports.

    Runs offline with the cache off: these cases fail while reading the
    project, before the resolve would reach an index.
    """
    _lock_cli(
        str(pyproject),
        "--output",
        str(out),
        "--reproduce",
        "--offline",
        "True",
        "--no-cache",
        *extra,
        status=status,
    )


def _remedy(*arguments: str) -> str:
    """Return the command text a --reproduce failure names for this ``nab lock`` run.

    Joined the way the message is, so a case lists arguments instead of one
    platform's quoting.
    """
    return _join_command(["nab", "lock", *arguments])


# --- fire cases: the resolver is never called ---


def test_tightened_direct_specifier_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.5"}))
    capsys.readouterr()
    before = out.read_bytes()
    pyproject.write_text('[project]\ndependencies = ["foo>=2.0"]\n', encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    err = capsys.readouterr().err
    assert "[project].dependencies requires foo>=2.0 but the lock pins foo 1.5" in err
    assert "is out of date" in err
    mock.assert_not_called()
    assert out.read_bytes() == before


def test_tightened_build_requirement_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """--reproduce proves a build lock stale from [build-system].requires."""
    body = '[project]\nname = "proj"\ndependencies = []\n'
    pyproject = _write_pyproject(
        tmp_path, body + '[build-system]\nrequires = ["foo"]\n'
    )
    out = tmp_path / "pylock.build.toml"
    _write_lock(pyproject, out, _result({"foo": "1.5"}), "--build-requirements")
    capsys.readouterr()
    pyproject.write_text(
        body + '[build-system]\nrequires = ["foo>=2.0"]\n', encoding="utf-8"
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--build-requirements", status=1)
    err = capsys.readouterr().err
    assert "[build-system].requires requires foo>=2.0 but the lock pins foo 1.5" in err
    remedy = _remedy(str(pyproject), "--output", str(out), "--build-requirements")
    assert f"re-run `{remedy}` to update it" in err
    mock.assert_not_called()


def test_locked_build_lock_defaults_to_the_build_lock_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without --output, --build-requirements checks pylock.build.toml."""
    monkeypatch.chdir(tmp_path)
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = []\n'
        '[build-system]\nrequires = ["foo"]\n',
    )

    _lock_cli(str(pyproject), "--reproduce", "--build-requirements", status=1)

    err = capsys.readouterr().err
    assert "no lockfile at pylock.build.toml" in err
    assert f"run `{_remedy(str(pyproject), '--build-requirements')}` first" in err


def test_locked_build_lock_checks_its_own_default_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale pylock.toml alongside must not decide the build lock's verdict."""
    monkeypatch.chdir(tmp_path)
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = ["bar"]\n'
        '[build-system]\nrequires = ["foo"]\n',
    )
    _write_lock(pyproject, tmp_path / "pylock.toml", _result({"bar": "9.9"}))
    _write_lock(
        pyproject,
        tmp_path / "pylock.build.toml",
        _result({"foo": "1.0"}),
        "--build-requirements",
    )
    capsys.readouterr()

    with patch(
        "nab._resolve.resolve_for_targets", _locked_mock(_result({"foo": "1.0"}))
    ):
        _lock_cli(str(pyproject), "--reproduce", "--build-requirements")

    assert "Lockfile pylock.build.toml is up to date." in capsys.readouterr().err


@pytest.mark.parametrize("defaults", [(), ("build",), ("main", "BUILD")])
def test_a_lock_offering_a_build_group_is_up_to_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], defaults: tuple[str, ...]
) -> None:
    """The configured build name remains valid with or without defaults."""
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = ["foo"]\n'
        '[build-system]\nrequires = ["foo"]\n'
        '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n'
        f"default-groups = {list(defaults)!r}\n",
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    assert tomli.loads(out.read_text())["dependency-groups"] == ["build", "main"]

    before = out.read_bytes()
    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock)

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()
    assert out.read_bytes() == before


@pytest.mark.parametrize("defaults", [(), ("build",)])
def test_a_tightened_build_requirement_fires_with_a_build_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], defaults: tuple[str, ...]
) -> None:
    """The fast-fail tier sees the build side when build-group carries it."""
    body = '[project]\nname = "proj"\ndependencies = ["bar"]\n[build-system]\n'
    pyproject = _write_pyproject(
        tmp_path,
        body
        + 'requires = ["foo"]\n[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n'
        + f"default-groups = {list(defaults)!r}\n",
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"bar": "1.0", "foo": "1.5"}))
    capsys.readouterr()
    pyproject.write_text(
        body
        + 'requires = ["foo>=2.0"]\n'
        + '[tool.nab]\nbase-group = "main"\nbuild-group = "build"\n'
        + f"default-groups = {list(defaults)!r}\n",
        encoding="utf-8",
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    err = capsys.readouterr().err
    assert "[build-system].requires requires foo>=2.0 but the lock pins foo 1.5" in err
    mock.assert_not_called()


def test_a_renamed_build_group_is_out_of_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Renaming it renames a marker on every package it selects."""
    body = (
        '[project]\nname = "proj"\ndependencies = ["foo"]\n'
        '[build-system]\nrequires = ["foo"]\n'
        "[tool.nab]\n"
    )
    pyproject = _write_pyproject(
        tmp_path, body + 'base-group = "main"\nbuild-group = "build"\n'
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(
        body + 'base-group = "main"\nbuild-group = "builder"\n', encoding="utf-8"
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert "does not name 'builder' for the build requirements" in (
        capsys.readouterr().err
    )
    mock.assert_not_called()


def test_a_build_requirements_lock_ignores_the_project_group_names(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A build lock records no group names, so the checks must read none.

    A check reading ``base-group``, ``build-group`` or ``default-groups`` off
    the project would call every build lock stale for omitting them.
    """
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0.1"\ndependencies = ["bar"]\n'
        '[build-system]\nrequires = ["foo"]\n'
        "[dependency-groups]\n"
        'dev = ["bb"]\n'
        "[tool.nab]\n"
        'base-group = "base"\n'
        'build-group = "build"\n'
        'default-groups = ["dev"]\n',
    )
    out = tmp_path / "pylock.build.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}), "--build-requirements")
    capsys.readouterr()
    written = tomli.loads(out.read_text())
    assert "default-groups" not in written
    assert "dependency-groups" not in written

    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock, "--build-requirements")

    assert f"Lockfile {out} is up to date." in capsys.readouterr().err
    mock.assert_called_once()


def test_saved_build_lock_rechecks_only_the_build_requirements(
    tmp_path: Path,
) -> None:
    member = tmp_path / "member"
    member.mkdir()
    member_project = member / "pyproject.toml"
    member_project.write_text(
        '[project]\nname = "member"\nversion = "0.1"\ndependencies = ["runtime"]\n',
        encoding="utf-8",
    )
    body = (
        '[project]\nname = "root"\nversion = "0.1"\n'
        '[build-system]\nrequires = ["foo"]\n'
        '[tool.nab.workspace]\nmembers = ["member"]\n'
    )
    pyproject = _write_pyproject(tmp_path, body)
    out = tmp_path / "pylock.build.toml"
    selection = ("--build-requirements", "--no-emit-workspace")
    _write_lock(pyproject, out, _result({"foo": "1.0"}), *selection)

    pyproject.write_text(body.replace('["foo"]', '["foo>=1"]'), encoding="utf-8")
    _lock_cli(str(pyproject), "--output", str(out), "--locked", *selection)

    pyproject.write_text(body.replace('["foo"]', '["foo>=2"]'), encoding="utf-8")
    _lock_cli(str(pyproject), "--output", str(out), "--locked", *selection, status=1)


def test_tightened_constraint_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "3.1"}))
    capsys.readouterr()
    pyproject.write_text(
        '[project]\ndependencies = ["foo"]\n[tool.nab]\nconstraints = ["foo<3"]\n',
        encoding="utf-8",
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert (
        "the constraint foo<3 is violated by the pinned foo 3.1"
        in capsys.readouterr().err
    )
    mock.assert_not_called()


def test_added_declared_default_group_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = (
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
        "[dependency-groups]\n"
        'test = ["bb"]\n'
    )
    pyproject = _write_pyproject(tmp_path, body)
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(
        f'{body}[tool.nab]\ndefault-groups = ["test"]\n', encoding="utf-8"
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    err = capsys.readouterr().err
    assert "built with default-groups {} but this run selects {test}" in err
    assert "is out of date" in err
    mock.assert_not_called()


def test_constraint_not_splitting_the_minor_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No boundary inside the minor, so the target's floor decides the marker.
    pyproject = _write_pyproject(
        tmp_path,
        "[project]\n"
        "dependencies = ['foo']\n"
        "[tool.nab]\n"
        "constraints = ['foo<1.0 ; python_full_version >= \"3.9\"']\n"
        "[tool.nab.environment]\n"
        'python = "3.11"\n',
    )
    out = tmp_path / "pylock.toml"
    out.write_text(
        'lock-version = "1.0"\n'
        'created-by = "nab"\n\n'
        + _foo_package("1.5", 'python_full_version >= \\"3.11\\"'),
        encoding="utf-8",
    )

    mock = _locked_mock(_result({"foo": "1.5"}))
    _run_locked(pyproject, out, mock, status=1)
    assert (
        "the constraint foo<1.0 is violated by the pinned foo 1.5"
        in capsys.readouterr().err
    )
    mock.assert_not_called()


def test_changed_requires_python_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = ">=3.8"\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(
        '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = ">=3.9"\n',
        encoding="utf-8",
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert (
        "the lockfile requires-python >=3.8 does not match this run's >=3.9"
        in capsys.readouterr().err
    )
    mock.assert_not_called()


def test_optional_dependency_markers_use_the_selected_extra(registry: Registry) -> None:
    registry.declarations = {"included": {"1": ()}, "excluded": {"1": ()}}
    registry.project.write_text(
        '[project]\nname="app"\nversion="1"\ndependencies=[]\n'
        "[project.optional-dependencies]\n"
        """fast = ['included; extra == "fast"', 'excluded; extra != "fast"']\n""",
        encoding="utf-8",
    )
    assert registry.command("--extras", "fast") == 0
    assert registry.versions() == {"included": "1"}
    assert registry.command("--extras", "fast", "--locked") == 0

    saved = registry.output.read_bytes()
    project = registry.project.read_text(encoding="utf-8")
    registry.project.write_text(
        project.replace("excluded;", "unused;"), encoding="utf-8"
    )
    assert registry.command("--extras", "fast", "--locked") == 0
    assert registry.output.read_bytes() == saved

    registry.project.write_text(
        project.replace("included;", "included>=2;"), encoding="utf-8"
    )
    assert registry.command("--extras", "fast", "--locked") == 1
    assert registry.output.read_bytes() == saved


@pytest.mark.parametrize("requirement", ["bar>=2", 'bar>=2; extra == "dev"'])
def test_selected_extra_specifier_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], requirement: str
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = ["foo"]\n'
        "[project.optional-dependencies]\n"
        f"dev = ['{requirement}']\n",
    )
    out = tmp_path / "pylock.toml"
    _write_lock(
        pyproject, out, _result({"foo": "1.0", "bar": "1.0"}), "--extras", "dev"
    )
    capsys.readouterr()

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--extras", "dev", status=1)
    assert "the 'dev' extra requires bar>=2 but the lock pins bar 1.0" in (
        capsys.readouterr().err
    )
    mock.assert_not_called()


def test_selected_group_specifier_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo"]\n[dependency-groups]\ntest = ["bar>=2"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(
        pyproject, out, _result({"foo": "1.0", "bar": "1.0"}), "--groups", "test"
    )
    capsys.readouterr()

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--groups", "test", status=1)
    assert "the 'test' dependency group requires bar>=2 but the lock pins bar 1.0" in (
        capsys.readouterr().err
    )
    mock.assert_not_called()


def test_missing_direct_requirement_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text('[project]\ndependencies = ["foo", "bar"]\n', encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert (
        "[project].dependencies requires bar and its marker applies here, but the"
        " lock has no bar pin" in capsys.readouterr().err
    )
    mock.assert_not_called()


def test_python_flag_activates_a_marker_and_fires_without_resolving(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # nab needs 3.10, so this marker is inactive on any host that runs the
    # suite: only --python makes the requirement active.
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo; python_version < \\"3.10\\""]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({}))
    capsys.readouterr()

    mock = _locked_mock(_result({}))
    _run_locked(pyproject, out, mock, "--python", "3.9", status=1)
    assert (
        "[project].dependencies requires foo and its marker applies here, but the"
        " lock has no foo pin" in capsys.readouterr().err
    )
    mock.assert_not_called()


# --- fall-through cases: the resolver is always called ---


def test_satisfiable_and_reproducible_falls_through_up_to_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo>=1.0"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    before = out.read_bytes()

    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock)

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()
    assert out.read_bytes() == before


@pytest.mark.parametrize("replacement", [None, b"broken = [", b"\xff"])
def test_lock_becomes_unreadable_during_reproduction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], replacement: bytes | None
) -> None:
    project = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    output = tmp_path / "pylock.toml"
    result = _result({"foo": "1.0"})
    _write_lock(project, output, result)
    capsys.readouterr()

    def edit_committed_lock(*_args: object, **_kwargs: object) -> ResolveResult:
        if replacement is None:
            output.unlink()
        else:
            output.write_bytes(replacement)
        return result

    with patch("nab._resolve.resolve_for_targets", side_effect=edit_committed_lock):
        _lock_cli(str(project), "--output", str(output), "--reproduce", status=1)

    assert f"--reproduce: cannot read lockfile {output}" in capsys.readouterr().err


def test_a_reordered_selection_falls_through_up_to_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flag order is no part of the selection, so the lock is still up to date."""
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = ["foo"]\n'
        "[project.optional-dependencies]\n"
        'xb = ["foo"]\nxa = ["foo"]\n'
        "[dependency-groups]\n"
        'gb = ["foo"]\nga = ["foo"]\n',
    )
    out = tmp_path / "pylock.toml"
    selection = ["--groups", "gb", "ga", "--extras", "xb", "xa"]
    _write_lock(pyproject, out, _result({"foo": "1.0"}), *selection)
    capsys.readouterr()
    before = out.read_bytes()

    reordered = ["--groups", "ga", "gb", "--extras", "xa", "xb"]
    mock = _locked_mock()
    _run_locked(pyproject, out, mock, *reordered)

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()
    assert out.read_bytes() == before


def test_all_groups_falls_through_up_to_date_on_a_listed_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--all-groups`` reaches the same names, in the order they are declared."""
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = ["foo"]\n'
        "[dependency-groups]\n"
        'gb = ["foo"]\nga = ["foo"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}), "--groups", "ga", "gb")
    capsys.readouterr()

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--all-groups")

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()


def test_the_base_group_named_in_default_groups_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A declared default-groups keeps the name, so the tier must not fire."""
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0.1"\ndependencies = ["foo"]\n'
        "[dependency-groups]\n"
        'dev = ["bb"]\n'
        "[tool.nab]\n"
        'base-group = "base"\n'
        'default-groups = ["dev", "base"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0", "bb": "1.0"}))
    capsys.readouterr()
    assert tomli.loads(out.read_text())["default-groups"] == ["base", "dev"]

    mock = _locked_mock(_result({"foo": "1.0", "bb": "1.0"}))
    _run_locked(pyproject, out, mock)

    assert f"Lockfile {out} is up to date." in capsys.readouterr().err
    mock.assert_called_once()


def test_non_sticky_stale_falls_through_out_of_date(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        hermetic_roots, '[project]\ndependencies = ["foo>=1.0"]\n'
    )
    out = hermetic_roots / "pylock.toml"
    arguments = (
        str(pyproject),
        "--output",
        str(out),
        "--offline",
        "True",
        "--no-cache",
    )
    files = [
        WheelFile(
            filename=f"foo-{version}-py3-none-any.whl",
            url=f"https://example.com/foo-{version}-py3-none-any.whl",
            hashes=(("sha256", "a" * 64),),
            has_metadata=True,
            version=version,
            requires_python=None,
            upload_time=None,
        )
        for version in ("1.0", "2.0")
    ]

    coordinator = make_coordinator(
        files[:1], package="foo", auto_metadata=True, offline=True
    )
    with patch(
        "nab_project.resolve.FetchCoordinator", return_value=nullcontext(coordinator)
    ):
        _lock_cli(*arguments)
        lock = tomli.loads(out.read_text())
        assert [
            (package["name"], package["version"]) for package in lock["packages"]
        ] == [("foo", "1.0")]
        before = out.read_bytes()
        capsys.readouterr()

        _lock_cli(*arguments, "--reproduce")
        assert "is up to date" in capsys.readouterr().err
        assert out.read_bytes() == before

    coordinator = make_coordinator(
        files, package="foo", auto_metadata=True, offline=True
    )
    with (
        patch(
            "nab_project.resolve.FetchCoordinator",
            return_value=nullcontext(coordinator),
        ),
        patch(
            "nab._resolve.resolve_for_targets", wraps=_resolve.resolve_for_targets
        ) as resolve_spy,
    ):
        _lock_cli(*arguments, "--reproduce", status=1)

    assert "out of date" in capsys.readouterr().err
    resolve_spy.assert_called_once()
    assert out.read_bytes() == before


def test_a_deeply_nested_extra_table_falls_through_out_of_date(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Deeply nested committed tables reach a verdict without being rendered.

    tomli parses table depths the writer cannot write back, so the
    comparison must not round-trip the committed lock through the writer.
    """
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo>=1.0"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    # Past the writer's per-level recursion, inside the part count tomli takes.
    deep = ".".join(f"k{level}" for level in range(995))
    with out.open("a", encoding="utf-8") as handle:
        handle.write(f"\n[{deep}]\nx = 1\n")

    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock, status=1)
    err = capsys.readouterr().err
    remedy = _remedy(str(pyproject), "--output", str(out))

    assert f"is out of date\n    try: re-run `{remedy}` to update it" in err

    mock.assert_called_once()


def test_a_stale_build_lock_names_the_build_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The post-resolve verdict must send the user to the file it just read."""
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\ndependencies = []\n'
        '[build-system]\nrequires = ["foo>=1.0"]\n',
    )
    out = tmp_path / "pylock.build.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}), "--build-requirements")
    capsys.readouterr()

    mock = _locked_mock(_result({"foo": "2.0"}))
    _run_locked(pyproject, out, mock, "--build-requirements", status=1)
    err = capsys.readouterr().err
    remedy = _remedy(str(pyproject), "--output", str(out), "--build-requirements")

    assert f"is out of date\n    try: re-run `{remedy}` to update it" in err

    mock.assert_called_once()


def test_prerelease_pin_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The pin satisfies the direct specifier and the constraint, so neither fires.
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo>=2.0b1"]\n'
        '[tool.nab]\nconstraints = ["foo<3"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "2.0b1"}))
    capsys.readouterr()

    mock = _locked_mock(_result({"foo": "2.0b1"}))
    _run_locked(pyproject, out, mock)

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()


def test_marker_inactive_absent_requirement_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo", "bar; python_version < \\"2.0\\""]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()

    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock)

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()


def test_python_flag_deactivates_a_marker_and_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The mirror of the fire case: active on any host that runs the suite,
    # inactive at 3.9, so the lock having no foo pin does not disqualify it.
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo; python_version >= \\"3.10\\""]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({}))
    capsys.readouterr()

    mock = _locked_mock(_result({}))
    _run_locked(pyproject, out, mock, "--python", "3.9")

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()


def test_unreadable_requirement_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text('[project]\ndependencies = ["foo (=="]\n', encoding="utf-8")

    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock)

    mock.assert_called_once()


def test_requires_python_excludes_host_reports_the_declaration_not_staleness(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A requires-python excluding the host skips the validity check, so the run
    # fails on the declaration rather than reporting a stale lock; the lock is
    # written under a --python the declaration admits.
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = ">=99"\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}), "--python", "99.0")
    capsys.readouterr()

    mock = _locked_mock(_result({"foo": "1.0"}))
    _run_locked(pyproject, out, mock, status=1)

    err = capsys.readouterr().err
    assert "excludes the resolve target" in err
    assert "out of date" not in err
    mock.assert_not_called()


def test_dropped_workspace_member_direct_dep_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # --no-emit-workspace drops the member from the lock, so the presence
    # check must fall through rather than fire on its absence.
    member = tmp_path / "alpha"
    member.mkdir()
    (member / "pyproject.toml").write_text(
        '[project]\nname = "alpha"\nversion = "0"\n', encoding="utf-8"
    )
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "ws"\nversion = "0"\ndependencies = ["alpha", "foo"]\n'
        '[tool.nab.workspace]\nmembers = ["alpha"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(
        pyproject,
        out,
        _result({"alpha": "0", "foo": "1.0"}),
        "--no-emit-workspace",
    )
    capsys.readouterr()

    mock = _locked_mock(_result({"alpha": "0", "foo": "1.0"}))
    _run_locked(pyproject, out, mock, "--no-emit-workspace")

    assert "is up to date" in capsys.readouterr().err
    mock.assert_called_once()


def _foo_package(version: str, marker: str) -> str:
    return (
        "[[packages]]\n"
        'name = "foo"\n'
        f'version = "{version}"\n'
        'index = "pypi"\n'
        f'marker = "{marker}"\n\n'
        "[packages.sdist]\n"
        f'name = "foo-{version}.tar.gz"\n'
        f'url = "https://example.com/foo-{version}.tar.gz"\n'
        "[packages.sdist.hashes]\n"
        f'sha256 = "{"b" * 64}"\n\n'
        "[[packages.wheels]]\n"
        f'name = "foo-{version}-py3-none-any.whl"\n'
        f'url = "https://example.com/foo-{version}-py3-none-any.whl"\n'
        "[packages.wheels.hashes]\n"
        f'sha256 = "{"a" * 64}"\n\n'
    )


def test_conflict_fork_duplicate_pins_fall_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The lock holds two foo pins under disjoint conflict-fork markers, so no
    # single version stands for foo and the tier falls through.
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        'old = ["foo<2"]\n'
        'new = ["foo>=2"]\n'
        "[tool.nab]\n"
        'conflicts = [[{extra = "old"}, {extra = "new"}]]\n',
    )
    out = tmp_path / "pylock.toml"
    out.write_text(
        'lock-version = "1.0"\n'
        "extras = [\n"
        '    "new",\n'
        '    "old",\n'
        "]\n"
        'created-by = "nab"\n\n'
        + _foo_package("1.5", "'old' in extras")
        + _foo_package("2.5", "'new' in extras"),
        encoding="utf-8",
    )

    mock = _locked_mock(_result({"foo": "1.5"}))
    _run_locked(pyproject, out, mock, "--extras", "old", "new", status=1)
    err = capsys.readouterr().err
    assert "the lock pins foo" not in err
    mock.assert_called_once()


def test_micro_gated_constraint_falls_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A bare-minor target resolves once per micro slice, so a constraint gated
    # below the boundary says nothing about the pin the slice above produced.
    pyproject = _write_pyproject(
        tmp_path,
        "[project]\n"
        "dependencies = ['foo ; python_full_version >= \"3.11.4\"']\n"
        "[tool.nab]\n"
        "constraints = ['foo<1.0 ; python_full_version < \"3.11.4\"']\n"
        "[tool.nab.environment]\n"
        'python = "3.11"\n',
    )
    out = tmp_path / "pylock.toml"
    out.write_text(
        'lock-version = "1.0"\n'
        'created-by = "nab"\n\n'
        + _foo_package("1.5", 'python_full_version >= \\"3.11.4.dev0\\"'),
        encoding="utf-8",
    )

    mock = _locked_mock(_result({"foo": "1.5"}))
    _run_locked(pyproject, out, mock, status=1)
    assert "the constraint foo<1.0" not in capsys.readouterr().err
    mock.assert_called_once()


# --- invalid invocation: the tier defers and the resolve reports why ---


def test_undeclared_group_reports_the_group_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
        "[dependency-groups]\n"
        'test = ["bb"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()

    _run_locked_unmocked(pyproject, out, "--groups", "dev", status=1)
    err = capsys.readouterr().err
    assert "Dependency group 'dev' not found" in err
    assert "is out of date" not in err
    assert "re-run `nab lock" not in err


def test_undeclared_default_group_reports_the_group_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = (
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
        "[dependency-groups]\n"
        'test = ["bb"]\n'
    )
    pyproject = _write_pyproject(tmp_path, body)
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(
        f'{body}[tool.nab]\ndefault-groups = ["dev"]\n', encoding="utf-8"
    )

    _run_locked_unmocked(pyproject, out, status=1)
    err = capsys.readouterr().err
    assert "Dependency group 'dev' not found" in err
    assert "is out of date" not in err
    assert "re-run `nab lock" not in err


def test_undeclared_project_default_group_reports_the_group_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
        "[dependency-groups]\n"
        'test = ["bb"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()

    _run_locked_unmocked(pyproject, out, "--project-default-group", "dev", status=1)
    err = capsys.readouterr().err
    assert "Dependency group 'dev' not found" in err
    assert "is out of date" not in err
    assert "re-run `nab lock" not in err


def test_undeclared_extra_reports_the_extra_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
        "[project.optional-dependencies]\n"
        'x = ["bb"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()

    _run_locked_unmocked(pyproject, out, "--extras", "typo", status=1)
    err = capsys.readouterr().err
    assert (
        "extra 'typo' is not declared in [project.optional-dependencies];"
        " defined: ['x']" in err
    )
    assert "is out of date" not in err
    assert "re-run `nab lock" not in err


def test_missing_build_system_reports_the_project_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n',
    )
    out = tmp_path / "pylock.build.toml"

    _run_locked_unmocked(pyproject, out, "--build-requirements", status=1)
    err = capsys.readouterr().err
    assert "declares no [build-system]" in err
    assert "run `nab lock" not in err


def test_unreadable_requirement_with_changed_envelope_reports_the_parse_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n'
        "[project.optional-dependencies]\n"
        'x = ["bb"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}), "--extras", "x")
    capsys.readouterr()
    pyproject.write_text(
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo (=="]\n',
        encoding="utf-8",
    )

    _run_locked_unmocked(pyproject, out, status=1)
    err = capsys.readouterr().err
    assert "[project].dependencies" in err
    assert "is out of date" not in err


@requires_int_limit
def test_intractable_requirement_marker_reports_the_marker_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A direct requirement gated on a marker the algebra refuses to decide.

    Whether the requirement is active cannot be read here, so the validity
    check treats it as indeterminate rather than as a missing pin.
    """
    literal = "1" * ((get_int_max_str_digits() or 4300) + 1)
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = ["foo"]\n',
    )
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(
        '[project]\nname = "proj"\nversion = "0"\n'
        f"dependencies = ['foo; python_full_version < \"{literal}\"']\n",
        encoding="utf-8",
    )

    _run_locked_unmocked(pyproject, out, status=1)
    err = capsys.readouterr().err
    assert "cannot lock: version literal" in err
    assert "is out of date" not in err


@requires_int_limit
def test_intractable_self_ref_marker_reports_the_marker_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A self-referencing extra whose marker the algebra refuses to decide.

    The refusal stops the pre-resolve read of the project's own requirements,
    so no validity check runs and the resolve reports the marker.
    """
    literal = "1" * ((get_int_max_str_digits() or 4300) + 1)
    body = (
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        'fast = ["foo"]\n'
    )
    pyproject = _write_pyproject(tmp_path, f'{body}all = ["proj[fast]"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}), "--extras", "all")
    capsys.readouterr()
    pyproject.write_text(
        f"{body}all = ['proj[fast]; python_full_version < \"{literal}\"']\n",
        encoding="utf-8",
    )

    _run_locked_unmocked(pyproject, out, "--extras", "all", status=1)
    err = capsys.readouterr().err
    assert "cannot lock: version literal" in err
    assert "is out of date" not in err


# --- --python cases: the flag is named, never the lock ---


def test_invalid_python_value_reports_the_flag_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed --python names the flag, not the stale lock."""
    body = '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = ">=3.8"\n'
    pyproject = _write_pyproject(tmp_path, body)
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(body.replace(">=3.8", ">=3.9"), encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--python", "3.x", status=1)
    err = capsys.readouterr().err
    assert "error: --python must be a version like '3.12' or '3.12.4', got '3.x'" in err
    assert "is out of date" not in err
    assert "re-run `nab lock" not in err
    mock.assert_not_called()


def test_invalid_python_value_is_reported_before_a_missing_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The missing-lock remedy would hand the rejected value back."""
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--python", "3.x", status=1)
    err = capsys.readouterr().err
    assert "error: --python must be a version like" in err
    assert "no lockfile" not in err
    assert "run `nab lock" not in err
    mock.assert_not_called()


def test_python_outside_requires_python_reports_the_declaration_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A --python the declaration excludes names requires-python, not the lock."""
    body = '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = ">=3.8"\n'
    pyproject = _write_pyproject(tmp_path, body)
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()
    pyproject.write_text(body.replace(">=3.8", ">=3.9"), encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--python", "3.7", status=1)
    err = capsys.readouterr().err
    assert "requires-python = '>=3.9' excludes the resolve target Python 3.7" in err
    assert "is out of date" not in err
    assert "re-run `nab lock" not in err
    mock.assert_not_called()


# --- precondition cases: no resolve runs ---


def test_missing_lock_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert "no lockfile" in capsys.readouterr().err
    mock.assert_not_called()


def test_invalid_toml_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    out.write_text('lock-version = "1.0"\n<<<<<<< HEAD\n', encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert "is not valid TOML" in capsys.readouterr().err
    mock.assert_not_called()


def test_oversized_integer_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], oversized_integer: str
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    out.write_text(
        f'lock-version = "1.0"\n[tool.other]\ncount = {oversized_integer}\n',
        encoding="utf-8",
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert "is not valid TOML" in capsys.readouterr().err
    mock.assert_not_called()


def test_non_pep751_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    out.write_text('title = "not a pylock"\n', encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert "not a valid PEP 751 lockfile" in capsys.readouterr().err
    mock.assert_not_called()


@requires_int_limit
def test_oversized_requires_python_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # PEP 440 puts no cap on release digits; int() refuses them only at compare time.
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\ndependencies = ["foo"]\n[tool.nab]\nrequires-python = ">=3.10"\n',
    )
    out = tmp_path / "pylock.toml"
    oversized = "9" * ((get_int_max_str_digits() or 4300) + 1)
    out.write_text(
        'lock-version = "1.0"\n'
        f'requires-python = ">={oversized}"\n'
        'created-by = "nab"\n'
        "packages = []\n",
        encoding="utf-8",
    )

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    err = capsys.readouterr().err
    assert "not a valid PEP 751 lockfile" in err
    assert "requires-python" in err
    mock.assert_not_called()


def test_unreadable_lock_precondition(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Reading a directory raises OSError, exercising the unreadable-lock branch.
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    out.mkdir()

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, status=1)
    assert "cannot read lockfile" in capsys.readouterr().err
    mock.assert_not_called()


def test_unsearchable_parent_precondition(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    deny_access: Callable[[Path], AbstractContextManager[None]],
) -> None:
    # EACCES lands on the presence check's stat, before any open.
    pyproject = _write_pyproject(tmp_path, '[project]\ndependencies = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.0"}))
    capsys.readouterr()

    mock = _locked_mock()
    with deny_access(out):
        _run_locked(pyproject, out, mock, status=1)

    err = capsys.readouterr().err
    assert "no lockfile" not in err
    assert "cannot read lockfile" in err
    assert "Permission denied" in err
    mock.assert_not_called()


# --- remedy cases: the failure names the run that rewrites the file ---


def test_remedy_keeps_the_extras_selection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Bare `nab lock` would rewrite the lock without the extra it was built for."""
    body = (
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
    )
    pyproject = _write_pyproject(tmp_path, body + 'gpu = ["foo"]\n')
    out = tmp_path / "pylock.toml"
    _write_lock(pyproject, out, _result({"foo": "1.5"}), "--extras", "gpu")
    capsys.readouterr()
    pyproject.write_text(body + 'gpu = ["foo>=2.0"]\n', encoding="utf-8")

    mock = _locked_mock()
    _run_locked(pyproject, out, mock, "--extras", "gpu", status=1)
    err = capsys.readouterr().err
    assert "the 'gpu' extra requires foo>=2.0 but the lock pins foo 1.5" in err
    remedy = _remedy(str(pyproject), "--output", str(out), "--extras", "gpu")
    assert f"re-run `{remedy}` to update it" in err
    mock.assert_not_called()


def test_remedy_names_a_custom_output_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lock kept off the default path must not send the user to ./pylock.toml."""
    monkeypatch.chdir(tmp_path)
    _write_pyproject(tmp_path, '[project]\nname = "proj"\ndependencies = []\n')
    out = Path("locks/pylock.toml")

    _lock_cli("--output", str(out), "--reproduce", status=1)

    err = capsys.readouterr().err
    remedy = _remedy("--output", str(out))

    assert f"no lockfile at {out} to check\n    try: run `{remedy}` first." in err


def test_remedy_puts_an_option_shaped_project_path_after_the_separator(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A project path that reads as an option is named after ``--``.

    ``Path`` drops the ``./`` the user typed, so a path nab accepted as
    ``./-weird.toml`` comes back out of the remedy as ``-weird.toml``.
    """
    monkeypatch.chdir(tmp_path)
    (tmp_path / "-weird.toml").write_text(
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n', encoding="utf-8"
    )

    _lock_cli(
        "./-weird.toml", "--offline", "True", "--no-cache", "--reproduce", status=1
    )

    refresh = ["--offline", "--no-cache", "--", "-weird.toml"]
    remedy = _remedy(*refresh)

    assert (
        f"no lockfile at pylock.toml to check\n    try: run `{remedy}` first."
        in capsys.readouterr().err
    )

    _lock_cli("--no-cache", *refresh)

    assert (tmp_path / "pylock.toml").is_file()


def test_remedy_attaches_an_option_shaped_output_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An output path that reads as an option is attached to ``--output``."""
    monkeypatch.chdir(tmp_path)
    _write_pyproject(
        tmp_path, '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
    )
    (tmp_path / "-sub").mkdir()
    out = Path("-sub/pylock.toml")

    _lock_cli(
        f"--output={out}", "--offline", "True", "--no-cache", "--reproduce", status=1
    )

    refresh = [f"--output={out}", "--offline", "--no-cache"]
    remedy = _remedy(*refresh)

    assert (
        f"no lockfile at {out} to check\n    try: run `{remedy}` first."
        in capsys.readouterr().err
    )

    _lock_cli("--no-cache", *refresh)

    assert (tmp_path / out).is_file()


def test_remedy_attaches_an_option_shaped_group_and_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected name that reads as an option is attached to the flag taking it.

    ``-dev`` is a real group nab selects and writes into the lock, so the
    remedy has to select it again.
    """
    monkeypatch.chdir(tmp_path)
    _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[dependency-groups]\n"
        '"-dev" = []\ntest = []\n',
    )

    refresh = [
        "--project-default-group=-dev",
        "--offline",
        *["--groups=-dev", "test"],
    ]

    _lock_cli(*refresh, "--reproduce", status=1)

    remedy = _remedy(*refresh)

    assert (
        f"no lockfile at pylock.toml to check\n    try: run `{remedy}` first."
        in capsys.readouterr().err
    )

    _lock_cli("--no-cache", *refresh)

    written = tomli.loads((tmp_path / "pylock.toml").read_text(encoding="utf-8"))

    assert written["dependency-groups"] == ["-dev", "test"]
    assert written["default-groups"] == ["-dev"]


def test_remedy_names_all_groups_and_all_extras_not_what_they_selected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``--all-groups`` reaches a declared name no expanded list could carry.

    Only the first value of a multi-value option may be option-shaped, so a
    ``-dev`` declared after ``test`` has no place in the expanded list.
    """
    monkeypatch.chdir(tmp_path)
    _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        "gpu = []\n"
        "[dependency-groups]\n"
        'test = []\n"-dev" = []\n',
    )

    refresh = ["--offline", "--all-groups", "--all-extras"]

    _lock_cli(*refresh, "--reproduce", status=1)

    remedy = _remedy(*refresh)

    assert (
        f"no lockfile at pylock.toml to check\n    try: run `{remedy}` first."
        in capsys.readouterr().err
    )

    _lock_cli("--no-cache", *refresh)

    written = tomli.loads((tmp_path / "pylock.toml").read_text(encoding="utf-8"))

    assert written["dependency-groups"] == ["-dev", "test"]
    assert written["extras"] == ["gpu"]


def test_remedy_for_an_option_shaped_extra_fails_on_the_name_not_the_parse(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running the remedy reaches nab's refusal of ``-gpu``, not a parse error."""
    monkeypatch.chdir(tmp_path)
    _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        '"-gpu" = []\n',
    )

    refresh = ["--offline", "--extras=-gpu"]

    _lock_cli(*refresh, "--reproduce", status=1)

    remedy = _remedy(*refresh)

    assert (
        f"no lockfile at pylock.toml to check\n    try: run `{remedy}` first."
        in capsys.readouterr().err
    )

    _lock_cli("--no-cache", *refresh, status=1)

    assert "PEP 751 does not accept in 'extras'" in capsys.readouterr().err


def test_remedy_carries_every_run_shaping_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Anything that decides what the lock holds belongs in the remedy.

    Driving the CLI with the same arguments the remedy renders proves the
    walk still accepts them, multi-value ``--groups``/``--extras``
    included: a parse failure would exit 2 instead of naming the remedy.
    """
    monkeypatch.chdir(tmp_path)
    pyproject = _write_pyproject(
        tmp_path,
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        'cpu = ["foo"]\ngpu = ["foo"]\n'
        "[dependency-groups]\n"
        'dev = ["bar"]\ntest = ["bar"]\n',
    )
    out = Path("locks/pylock.toml")

    refresh = [
        str(pyproject),
        *["--output", str(out)],
        *["--project-resolution", "lowest"],
        *["--project-constraint", "foo<2"],
        *["--project-constraint", "bar<3"],
        *["--project-requires-python", ">=3.9"],
        *["--python", "3.12"],
        "--offline",
        *["--groups", "dev", "test"],
        *["--extras", "cpu", "gpu"],
        "--no-workspace-discovery",
        "--no-emit-workspace",
        "--upgrade",
    ]

    _lock_cli(*refresh, "--reproduce", status=1)

    err = capsys.readouterr().err

    assert (
        f"no lockfile at {out} to check\n    try: run `{_remedy(*refresh)}` first."
        in err
    )


def test_remedy_for_a_default_run_stays_bare(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run that shapes nothing gets the short command, not its own defaults."""
    monkeypatch.chdir(tmp_path)
    _write_pyproject(tmp_path, '[project]\nname = "proj"\ndependencies = []\n')

    _lock_cli("--reproduce", status=1)

    err = capsys.readouterr().err

    assert "no lockfile at pylock.toml to check\n    try: run `nab lock` first." in err


def test_following_the_remedy_makes_the_check_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running the printed remedy makes the next --reproduce check pass."""
    monkeypatch.chdir(tmp_path)
    body = (
        '[project]\nname = "proj"\nversion = "0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
    )
    pyproject = _write_pyproject(tmp_path, body + 'gpu = ["foo"]\n')
    out = tmp_path / "locks" / "pylock.toml"
    out.parent.mkdir()
    _write_lock(pyproject, out, _result({"foo": "1.5"}), "--extras", "gpu")
    pyproject.write_text(body + 'gpu = ["foo>=2.0"]\n', encoding="utf-8")
    capsys.readouterr()
    refresh = [str(pyproject), "--output", str(out), "--extras", "gpu"]

    _run_locked(
        pyproject,
        out,
        _locked_mock(_result({"foo": "2.0"})),
        "--extras",
        "gpu",
        status=1,
    )

    assert f"re-run `{_remedy(*refresh)}` to update it" in capsys.readouterr().err

    with patch(
        "nab._resolve.resolve_for_targets", _locked_mock(_result({"foo": "2.0"}))
    ):
        _lock_cli(*refresh)
    capsys.readouterr()

    _run_locked(
        pyproject, out, _locked_mock(_result({"foo": "2.0"})), "--extras", "gpu"
    )

    assert f"Lockfile {out} is up to date." in capsys.readouterr().err


def test_the_windows_remedy_quotes_what_cmd_reads_as_syntax() -> None:
    """A cmd.exe remedy wraps what the shell would otherwise read as syntax.

    ``<`` is the case that forces the choice: cmd reads it as a redirect
    unless it sits inside double quotes, and ``--project-constraint foo<2``
    is a remedy that carries one.
    """
    assert _quote_for_cmd(r"C:\proj\pyproject.toml") == r"C:\proj\pyproject.toml"

    assert _quote_for_cmd(r"C:\Program Files\proj") == r'"C:\Program Files\proj"'
    assert _quote_for_cmd('a\\"b') == r'"a\\""b"'
    assert _quote_for_cmd("foo<2") == '"foo<2"'
    assert _quote_for_cmd("") == '""'
    assert _quote_for_cmd('foo; sys_platform == "win32"') == (
        '"foo; sys_platform == ""win32"""'
    )


def test_windows_path_cannot_swallow_the_next_lock_option() -> None:
    command = _join_command(
        ["nab", "lock", "C:\\Program Files\\repo\\", "--output", "lock.toml"],
        windows=True,
    )

    assert command == r'nab lock "C:\Program Files\repo\\" --output lock.toml'


def test_lock_remedy_quotes_constraints_for_the_target_shell() -> None:
    arguments = ["nab", "lock", "--project-constraint", "foo<2", "a b", ""]
    windows = 'nab lock --project-constraint "foo<2" "a b" ""'
    posix = "nab lock --project-constraint 'foo<2' 'a b' ''"

    assert _join_command(arguments, windows=True) == windows
    assert _join_command(arguments, windows=False) == posix
    assert _join_command(arguments) == (windows if sys.platform == "win32" else posix)
