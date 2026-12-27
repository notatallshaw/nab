"""Version bounds on workspace edges and independently supplied requirements."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from nab.cli import run
from nab_project import toml_io
from nab_test_support.lockfiles import table, tables

from ._local_artifacts import make_wheel_archive, publish_artifacts

if TYPE_CHECKING:
    from pathlib import Path

WORKSPACE = '[tool.nab.workspace]\nmembers=["sql","google","leaf"]\n'
OPT_IN = WORKSPACE.replace('"google"', '{path="google", ignore-version-bounds=true}')
ROOT = '[project]\nname="app"\nversion="1"\ndependencies=["sql[google]"]\n'


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    for path, name, extra in [
        (
            "sql",
            "sql",
            "[project.optional-dependencies]\ngoogle=[\"google-provider[feature]>=23.1; python_version >= '3'\"]\n",
        ),
        (
            "google",
            "google-provider",
            '[project.optional-dependencies]\nfeature=["leaf"]\n',
        ),
        ("leaf", "leaf", ""),
    ]:
        directory = tmp_path / path
        directory.mkdir()
        (directory / "pyproject.toml").write_text(
            f'[project]\nname="{name}"\nversion="23.0"\n{extra}', encoding="utf-8"
        )
    project = tmp_path / "pyproject.toml"
    project.write_text(ROOT + WORKSPACE, encoding="utf-8")
    return project


def test_member_extra_uses_real_checkout_version(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ("lock", "--format", "uv", "--offline")
    assert run(args) == 1
    hint = capsys.readouterr().err
    assert "ignore-version-bounds = true" in hint
    assert "workspace member 'google'" in hint

    checkout.write_text(ROOT + OPT_IN, encoding="utf-8")

    assert run(args) == 0
    lock = toml_io.load_path(checkout.with_name("uv.lock"))
    packages = {p["name"]: p for p in tables(lock, "package")}
    google = packages["google-provider"]
    assert google["version"] == "23.0"
    assert google["source"] == {"editable": "google"}
    assert "leaf" in packages
    assert table(packages["sql"], "optional-dependencies")["google"] == [
        {"name": "google-provider", "extra": ["feature"]}
    ]
    assert run((*args, "--locked")) == 0
    assert run((*args, "--reproduce")) == 0

    checkout.write_text(ROOT + WORKSPACE, encoding="utf-8")
    assert run((*args, "--locked")) == 1


@pytest.mark.parametrize(
    "separate_config", [False, True], ids=["pyproject", "nab-toml"]
)
def test_member_inherits_policy_but_nonmember_does_not(
    checkout: Path, capsys: pytest.CaptureFixture[str], *, separate_config: bool
) -> None:
    if separate_config:
        checkout.write_text(ROOT, encoding="utf-8")
        checkout.with_name("nab.toml").write_text(
            OPT_IN.replace("[tool.nab.workspace]", "[workspace]"), encoding="utf-8"
        )
    else:
        checkout.write_text(ROOT + OPT_IN, encoding="utf-8")

    member = checkout.parent / "sql/pyproject.toml"
    assert run(("lock", str(member), "--extras", "google", "--offline")) == 0
    stranger = checkout.parent / "other/pyproject.toml"
    stranger.parent.mkdir()
    stranger.write_text(
        '[project]\nname="other"\nversion="1"\ndependencies=["google-provider>=23.1"]\n',
        encoding="utf-8",
    )
    assert run(("lock", str(stranger), "--offline")) == 1
    assert "ignore-version-bounds" not in capsys.readouterr().err


@pytest.mark.parametrize(
    "separate_config", [False, True], ids=["pyproject", "nab-toml"]
)
def test_nested_project_can_lock_under_empty_workspace(
    tmp_path: Path, *, separate_config: bool
) -> None:
    root = tmp_path / "pyproject.toml"
    root_text = '[project]\nname="root"\nversion="1"\n'
    if separate_config:
        root.with_name("nab.toml").write_text("[workspace]\n", encoding="utf-8")
    else:
        root_text += "[tool.nab.workspace]\n"
    root.write_text(root_text, encoding="utf-8")

    nested = tmp_path / "nested" / "pyproject.toml"
    nested.parent.mkdir()
    nested.write_text('[project]\nname="child"\nversion="1"\n', encoding="utf-8")
    output = nested.with_name("pylock.toml")

    assert run(("lock", str(nested), "--offline", "--output", str(output))) == 0
    assert toml_io.load_path(output)["packages"] == []


def test_registry_bound_still_applies(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    index = checkout.parent / "index"
    name = "external"
    wheel = make_wheel_archive(
        name,
        "1",
        "Metadata-Version: 2.2\nName: external\nVersion: 1\nRequires-Dist: google-provider>=23.1",
        "py3-none-any",
    )
    publish_artifacts(index, name, {"external-1-py3-none-any.whl": wheel})
    index_config = (
        f'[[tool.nab.indexes]]\nname="only"\nurl={json.dumps(index.as_uri())}\n'
    )
    checkout.write_text(
        ROOT.replace('["sql[google]"]', '["sql[google]","external"]')
        + OPT_IN
        + index_config,
        encoding="utf-8",
    )
    assert run(("lock", "--offline")) == 1
    assert "google-provider" in capsys.readouterr().err

    checkout.write_text(
        ROOT.replace("sql[google]", "external") + WORKSPACE + index_config,
        encoding="utf-8",
    )
    assert run(("lock", "--offline")) == 1
    error = capsys.readouterr().err
    assert "google-provider" in error
    assert "ignore-version-bounds" not in error


def test_explicit_constraint_and_source_still_apply(checkout: Path) -> None:
    checkout.write_text(ROOT + OPT_IN, encoding="utf-8")
    assert (
        run(("lock", "--offline", "--project-constraint", "google-provider>=23.1")) == 1
    )
    with checkout.open("a", encoding="utf-8") as f:
        f.write(
            '[[tool.nab.local-sources]]\nname="google-provider"\npath="google"\neditable=true\n'
        )
    assert run(("lock", "--offline")) == 1


def test_config_get_keeps_the_exception_on_its_member(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.write_text(ROOT + OPT_IN, encoding="utf-8")

    assert run(("config", "get", "workspace")) == 0

    assert toml_io.loads(capsys.readouterr().out)["members"] == [
        "sql",
        {"path": "google", "ignore-version-bounds": True},
        "leaf",
    ]


@pytest.mark.parametrize(
    "member",
    [
        pytest.param('"google"', id="path"),
        pytest.param('{path="google"}', id="implicit-false"),
        pytest.param(
            '{path="google", ignore-version-bounds=false}', id="explicit-false"
        ),
    ],
)
def test_root_version_mismatch_suggests_the_workspace_member(
    checkout: Path, capsys: pytest.CaptureFixture[str], member: str
) -> None:
    root = ROOT.replace("sql[google]", "google-provider>=23.1")
    checkout.write_text(root + WORKSPACE.replace('"google"', member), encoding="utf-8")

    assert run(("lock", "--offline")) == 1
    assert "ignore-version-bounds = true" in capsys.readouterr().err

    assert (
        run(("lock", "--offline", "--project-constraint", "google-provider>=23.1")) == 1
    )
    assert "ignore-version-bounds" not in capsys.readouterr().err


def test_runtime_hint_is_absent_when_locking_build_requirements(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.write_text(
        ROOT + WORKSPACE + '[build-system]\nrequires=["google-provider>=23.1"]\n',
        encoding="utf-8",
    )

    assert run(("lock", "--offline", "--build-requirements")) == 1
    assert "ignore-version-bounds" not in capsys.readouterr().err


def test_imported_plan_requirement_keeps_its_bound(
    checkout: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    checkout.write_text(
        ROOT + OPT_IN + '[tool.nab.input-sources.incoming]\npath="."\n'
        '[tool.nab.plans.task.inputs.incoming]\nrequirements-files=["incoming.txt"]\n',
        encoding="utf-8",
    )
    imported = checkout.parent / "incoming.txt"
    imported.write_text("google-provider>=23.1\n", encoding="utf-8")

    assert run(("lock", "--plan", "task", "--offline")) == 1
    assert "ignore-version-bounds" not in capsys.readouterr().err

    imported.write_text("google-provider>=23.0\n", encoding="utf-8")
    assert run(("lock", "--plan", "task", "--offline")) == 0


def test_second_member_still_has_to_satisfy_its_bound(checkout: Path) -> None:
    checkout.write_text(ROOT + OPT_IN, encoding="utf-8")
    sql = checkout.parent / "sql" / "pyproject.toml"
    document = sql.read_text().replace(
        "[project.optional-dependencies]",
        'dependencies=["leaf>=24"]\n[project.optional-dependencies]',
    )
    sql.write_text(document, encoding="utf-8")

    assert run(("lock", "--offline")) == 1
