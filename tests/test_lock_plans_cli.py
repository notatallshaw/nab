"""Named selections use the normal CLI, solver and saved-lock checker."""

from __future__ import annotations

import asyncio
import hashlib
import io
import tarfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
import respx
from packaging.pylock import Pylock

from nab.cli import run
from nab_project import resolve, toml_io, toml_writer
from nab_provider.testing import FakeFetchPort, make_metadata

from ._http_server import serve_directory
from ._local_artifacts import make_wheel_archive, publish_artifacts
from .lock_registry import Registry


@pytest.fixture
def named(registry: Registry) -> Registry:
    """Declare a test plan and a build plan in the temporary project."""
    registry.project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.10"\n'
        '[dependency-groups]\ntest=["a"]\nrelease=["b"]\n'
        '[build-system]\nrequires=["b"]\n'
        '[tool.nab]\nbuild-policy="never"\n'
        '[tool.nab.plans.dev]\ngroups=["test"]\n'
        '[tool.nab.plans.build]\ngroups=["release"]\nbuild-requirements=true\n'
    )
    return registry


def command(value: Registry, *args: str) -> int:
    """Exercise parsing and execution without replacing the lock implementation."""
    return run(("--no-progress", "lock", str(value.project), *args))


@pytest.mark.parametrize("version", ["2", '"invalid"'], ids=["number", "invalid-text"])
def test_uv_invalid_project_version_preserves_the_previous_lock(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], version: str
) -> None:
    project = tmp_path / "pyproject.toml"
    lock = tmp_path / "uv.lock"
    arguments = ("lock", str(project), "--offline", "--no-cache", "--format", "uv")
    declaration = '[project]\nname = "app"\ndependencies = []\n'
    project.write_text(declaration + 'version = "1"\n', encoding="utf-8")
    assert run((*arguments, "--output", str(lock))) == 0
    original = lock.read_bytes()
    capsys.readouterr()

    project.write_text(declaration + f"version = {version}\n", encoding="utf-8")

    assert run((*arguments, "--output", str(lock))) == 1
    assert "project.version" in capsys.readouterr().err
    assert lock.read_bytes() == original


@pytest.mark.parametrize(
    ("args", "source"),
    [
        ((), "plan 'dev': settings.requires-python"),
        (("--project-requires-python", "<3"), "--project-requires-python"),
        (
            ("--setting", 'project.requires-python="<3"'),
            "--setting project.requires-python",
        ),
    ],
)
def test_excluded_python_names_the_winning_plan_or_flag(
    named: Registry,
    capsys: pytest.CaptureFixture[str],
    args: tuple[str, ...],
    source: str,
) -> None:
    with named.project.open("a") as project:
        project.write('[tool.nab.plans.dev.settings]\nrequires-python="<3"\n')

    assert command(named, "--plan", "dev", *args) == 1
    assert f"{source} = '<3' excludes the resolve target" in capsys.readouterr().err


def test_plan_defaults_to_its_project_directory_and_checks_without_fetching(
    named: Registry,
) -> None:
    assert command(named, "--plan", "dev") == 0
    output = named.project.with_name("pylock.dev.toml")
    saved = output.read_bytes()
    doc = toml_io.load_path(output)
    assert {p["name"]: p["version"] for p in doc["packages"]} == {"a": "1", "b": "1"}
    assert doc["tool"]["nab"]["input-path"] == str(named.project)
    assert "--plan" in doc["tool"]["nab"]["command-line"]
    assert not list(named.project.parent.glob(".nab-lock-*.toml"))

    coordinator_count = len(named.coordinators)
    assert command(named, "--plan", "dev", "--locked") == 0
    assert len(named.coordinators) == coordinator_count
    assert output.read_bytes() == saved


def test_plan_can_lock_with_a_deep_table_from_another_tool(named: Registry) -> None:
    # TOML accepts this dotted key, but recursively copying its tables exhausts
    # the Python stack while preparing a plan.
    key = ".".join(["child"] * 600)
    with named.project.open("a", encoding="utf-8") as stream:
        stream.write(f"[tool.other]\n{key}=1\n")

    assert command(named, "--plan", "dev") == 0
    output = named.project.with_name("pylock.dev.toml")
    saved = output.read_bytes()
    assert command(named, "--plan", "dev", "--locked") == 0
    assert output.read_bytes() == saved


def test_all_plans_keep_build_inputs_separate_and_reuse_relative_cutoff(
    named: Registry,
) -> None:
    named.upload_time = "2020-01-01T00:00:00Z"
    with named.project.open("a") as file:
        file.write('[tool.nab.plans.build.settings]\nuploaded-prior-to="P7D"\n')
    assert command(named, "--all-plans") == 0
    build = toml_io.load_path(named.project.with_name("pylock.build.toml"))
    assert [p["name"] for p in build["packages"]] == ["b"]
    assert "--plan" in build["tool"]["nab"]["command-line"]
    assert "--all-plans" not in build["tool"]["nab"]["command-line"]
    assert command(named, "--all-plans", "--locked") == 0
    assert command(named, "--plan", "dev", "--reproduce") == 0


def test_project_policy_and_cli_table_subflags_keep_their_precedence(
    named: Registry,
) -> None:
    with named.project.open("a") as file:
        file.write(
            '[tool.nab.matrix]\npython="==3.12"\nplatforms=["linux_x86_64","windows_amd64"]\n'
            '[tool.nab.plans.dev.settings]\nmode="specific"\n'
            '[tool.nab.plans.dev.settings.environment]\npython="3.12"\nplatform="linux_x86_64"\n'
        )
    assert command(named, "--plan", "dev", "--project-environment-python", "3.13") == 0
    doc = toml_io.load_path(named.project.with_name("pylock.dev.toml"))
    assert any('python_version == "3.13"' in env for env in doc["environments"])
    assert any('sys_platform == "linux"' in env for env in doc["environments"])


@pytest.mark.parametrize(
    ("setting", "location"),
    [
        ('matrix = {python="==3.11.4", platforms=["linux_x86_64"]}', "settings.matrix"),
        ("packages = []", "settings.package-rules"),
        ("package-rules = {}", "settings.packages"),
    ],
)
def test_plan_settings_errors_name_the_setting_in_the_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], setting: str, location: str
) -> None:
    project = tmp_path / "pyproject.toml"
    project.write_text('[project]\nname="app"\nversion="1"\n')
    (tmp_path / "nab.toml").write_text(f"[plans.My_Plan.settings]\n{setting}\n")

    assert run(("lock", str(project), "--plan", "my-plan", "--offline")) == 1
    error = capsys.readouterr().err
    assert "plan 'my-plan'" in error
    assert f"this plan's {location}" in error


def test_local_source_groups_are_prepared_without_rebinding_relative_sources(
    named: Registry,
) -> None:
    source = named.project.parent / "upstream"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname="upstream"\ndependencies=["a"]\n'
        '[project.optional-dependencies]\ntesting=["b"]\n'
        '[dependency-groups]\ntest=["upstream[testing]"]\n'
        "[build-system]\nrequires=[]\n"
    )
    with named.project.open("a") as file:
        file.write(
            '[tool.nab.input-sources.test]\npath="upstream"\n[tool.nab.plans.dev.inputs.test]\nprojects=[{groups=["test"],dependencies=true}]\n'
        )
    assert command(named, "--plan", "dev") == 0
    assert command(named, "--plan", "dev", "--locked") == 0
    (source / "pyproject.toml").write_text(
        '[project]\nname="upstream"\ndependencies=["missing"]\n[build-system]\nrequires=[]\n[dependency-groups]\ntest=[]\n'
    )
    assert command(named, "--plan", "dev", "--locked") == 1


def test_runtime_only_source_does_not_read_dependency_groups(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = tmp_path / "upstream"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        'dependency-groups = 1\n[project]\nname = "upstream"\ndependencies = []\n',
        encoding="utf-8",
    )
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project]\nname = "app"\nversion = "1"\n'
        '[tool.nab.input-sources.upstream]\npath = "upstream"\n'
        "[tool.nab.plans.dev.inputs.upstream]\ndependencies = true\n",
        encoding="utf-8",
    )
    args = ("lock", str(project), "--plan", "dev", "--offline", "--no-cache")

    assert run(args) == 0
    saved = (tmp_path / "pylock.dev.toml").read_bytes()
    capsys.readouterr()

    with project.open("a", encoding="utf-8") as stream:
        stream.write('groups = ["test"]\n')

    assert run(args) == 1
    assert "[dependency-groups] must be a table" in capsys.readouterr().err
    assert (tmp_path / "pylock.dev.toml").read_bytes() == saved


def test_named_lock_accepts_nan_in_another_tools_settings(named: Registry) -> None:
    with named.project.open("a") as file:
        file.write("[tool.example]\nthreshold = nan\n")

    assert command(named, "--plan", "dev") == 0
    assert command(named, "--plan", "dev", "--locked") == 0


@pytest.mark.parametrize("format_name", ["pylock", "requirements-without-hashes"])
@pytest.mark.parametrize(
    ("old", "new"),
    [('test=["a"]', 'test=["b"]'), ("dependencies=true", "dependencies=1")],
)
def test_source_change_during_resolution_preserves_the_previous_lock(
    named: Registry,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    format_name: str,
    old: str,
    new: str,
) -> None:
    named.project.write_text(
        named.project.read_text().replace(
            "[tool.nab.plans.dev]", "[tool.nab.plans.dev]\ndependencies=true"
        )
    )
    args = ("--plan", "dev", "--format", format_name)
    assert command(named, *args) == 0
    output = named.project.with_name(
        "pylock.dev.toml" if format_name == "pylock" else "dev.requirements.txt"
    )
    previous = output.read_bytes()
    original = named.coordinator

    def changed(transport: object, **kwargs: object) -> nullcontext[FakeFetchPort]:
        result = original(transport, **kwargs)
        named.project.write_text(named.project.read_text().replace(old, new))
        return result

    monkeypatch.setattr("nab_project.resolve.FetchCoordinator", changed)
    assert command(named, *args) == 1
    assert output.read_bytes() == previous
    assert "inputs changed" in capsys.readouterr().err


def test_lock_imports_and_caches_archive_requirements(
    hermetic_roots: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source = hermetic_roots / "source"
    source.mkdir()
    archive_path = source / "release.tar.gz"
    metadata = b'[project]\nname = "upstream"\ndependencies = ["imported"]\n'
    with tarfile.open(archive_path, mode="w:gz") as archive:
        info = tarfile.TarInfo("release/pyproject.toml")
        info.size = len(metadata)
        archive.addfile(info, io.BytesIO(metadata))
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()

    index = hermetic_roots / "simple"
    wheel = make_wheel_archive(
        "imported", "1.0", make_metadata("imported", "1.0"), "py3-none-any"
    )
    publish_artifacts(index, "imported", {"imported-1.0-py3-none-any.whl": wheel})
    project = hermetic_roots / "pyproject.toml"
    output = hermetic_roots / "pylock.dev.toml"
    arguments = (
        "--no-progress",
        "lock",
        str(project),
        "--plan",
        "dev",
        "--cache-dir",
        str(hermetic_roots / "cache"),
        "--http-backend",
        "httpx",
    )

    async def lock_online() -> int:
        return run(arguments)

    monkeypatch.setenv("no_proxy", "127.0.0.1")
    with serve_directory(source) as base_url, respx.mock(using="httpx") as router:
        url = f"{base_url}/{archive_path.name}"
        # Observe the selected HTTPX client while the server supplies the bytes.
        request = router.get(url).pass_through()
        project.write_text(
            '[project]\nname = "root"\nversion = "1"\n'
            "[tool.nab.input-sources.shared]\n"
            f'url = "{url}"\nsha256 = "{digest}"\n'
            "[tool.nab.plans.dev.inputs.shared]\n"
            f'[[tool.nab.indexes]]\nname = "local"\nurl = "{index.as_uri()}"\n',
            encoding="utf-8",
        )

        assert run((*arguments, "--offline")) == 1
        assert "not cached" in capsys.readouterr().err
        assert not output.exists()
        assert request.call_count == 0

        assert asyncio.run(lock_online()) == 0
        assert request.call_count == 1
        saved = output.read_bytes()
        lock = Pylock.from_dict(toml_io.loads(saved.decode()))
        lock.validate()
        assert [package.name for package in lock.packages] == ["imported"]

        assert run((*arguments, "--locked", "--offline")) == 0
        assert run((*arguments, "--offline", "--no-cache")) == 1
        assert "not cached" in capsys.readouterr().err
        assert request.call_count == 1
        assert output.read_bytes() == saved


@pytest.mark.parametrize(
    "args",
    [
        pytest.param(("--plan", "missing"), id="unknown-lock"),
        pytest.param(("--plan", "dev", "--all-plans"), id="mixed-selections"),
        pytest.param(
            ("--all-plans", "--setting", 'user.plan="dev"'), id="plan-setting-and-all"
        ),
        pytest.param(
            ("--all-plans", "--output", "pylock.other.toml"), id="batch-output"
        ),
    ],
)
def test_invalid_selections_report_errors_without_a_traceback(
    named: Registry, capsys: pytest.CaptureFixture[str], args: tuple[str, ...]
) -> None:
    assert command(named, *args) == 1
    assert "Traceback" not in capsys.readouterr().err
    assert not named.coordinators
    assert not list(named.project.parent.glob("pylock.*.toml"))


def test_all_plans_overrides_an_environment_default(
    named: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("NAB_PLAN", "dev")
    assert command(named, "--all-plans") == 0
    assert named.project.with_name("pylock.dev.toml").is_file()
    assert named.project.with_name("pylock.build.toml").is_file()


def test_invalid_plan_name_identifies_the_setting(
    named: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(named, "--plan", "bad name") == 1
    assert "--plan 'bad name' is not a valid lock plan name" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("declaration", "problem"),
    [
        ('[tool.nab.plans.build.settings]\nstrategy="lowest"', "strategy"),
        ("[tool.nab.plans.build.settings]\nresolution=42", "resolution"),
        ('[tool.nab.plans.build.inputs.missing]\ngroups=["test"]', "missing"),
    ],
)
def test_invalid_later_plan_preserves_existing_locks(
    named: Registry, capsys: pytest.CaptureFixture[str], declaration: str, problem: str
) -> None:
    assert command(named, "--plan", "dev") == 0
    lock = named.project.with_name("pylock.dev.toml")
    previous = lock.read_bytes()
    coordinator_count = len(named.coordinators)
    named.add_release()
    with named.project.open("a") as file:
        file.write(declaration + "\n")

    assert command(named, "--all-plans") == 1
    assert lock.read_bytes() == previous
    assert len(named.coordinators) == coordinator_count
    message = capsys.readouterr().err
    assert "'build'" in message
    assert problem in message

    assert command(named, "--plan", "dev") == 0
    assert {p["version"] for p in toml_io.load_path(lock)["packages"]} == {"2"}


def test_batch_output_collisions_fail_before_writing(named: Registry) -> None:
    named.project.write_text(
        named.project.read_text()
        .replace('groups=["test"]', 'groups=["test"]\noutput="pylock.shared.toml"')
        .replace(
            'groups=["release"]', 'groups=["release"]\noutput="pylock.shared.toml"'
        )
    )
    assert command(named, "--all-plans") == 1
    assert not named.coordinators
    assert not named.project.with_name("pylock.shared.toml").exists()


def test_plain_group_selection_ignores_foreign_inputs(
    named: Registry,
) -> None:
    source = named.project.parent / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname="source"\ndependencies=["b"]\n[build-system]\nrequires=[]\n'
    )
    with named.project.open("a") as file:
        file.write('[tool.nab.input-sources.test]\npath="absent"\n')
    assert command(named, "--groups", "test", "--output", str(named.output)) == 0
    assert (
        command(named, "--groups", "test", "--locked", "--output", str(named.output))
        == 0
    )


def test_named_lock_rejects_an_override_before_replacing_the_file(
    named: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert command(named, "--plan", "dev") == 0
    assert command(named, "--plan", "dev", "--groups", "release") == 1
    document = toml_io.load_path(named.project.with_name("pylock.dev.toml"))
    assert [p["name"] for p in document["packages"]] == ["a", "b"]


def test_plan_with_an_explicit_output_and_requirements_format(
    named: Registry,
) -> None:
    output = named.project.parent / "dev.requirements.txt"
    assert (
        command(
            named,
            "--plan",
            "dev",
            "--format",
            "requirements-without-hashes",
            "--output",
            str(output),
        )
        == 0
    )
    assert output.read_text().splitlines() == ["a==1", "b==1"]
    assert (
        command(named, "--plan", "dev", "--format", "requirements-without-hashes") == 0
    )
    assert named.project.with_name("dev.requirements.txt").exists()


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param("offline=true", id="user-policy-in-project"),
        pytest.param("unknown=true", id="unknown-setting"),
        pytest.param('default-groups=["test"]', id="selection-in-settings"),
    ],
)
def test_named_project_policy_refusals_are_reported(
    named: Registry, settings: str
) -> None:
    with named.project.open("a") as file:
        file.write("[tool.nab.plans.dev.settings]\n" + settings + "\n")
    assert command(named, "--plan", "dev") == 1
    assert not named.coordinators


def test_a_script_cannot_select_a_plan(named: Registry) -> None:
    script = named.project.parent / "tool.py"
    script.write_text("# /// script\n# dependencies=[]\n# ///\n")
    assert run(("lock", "--script", str(script), "--plan", "dev")) == 1
    assert command(named, "--plan", "dev", "--build-requirements") == 1


def test_batch_provenance_replays_each_individual_plan(
    named: Registry,
) -> None:
    assert command(named, "--all-plans") == 0
    build = toml_io.load_path(named.project.with_name("pylock.build.toml"))
    arguments = build["tool"]["nab"]["command-line"]
    assert arguments[arguments.index("--plan") + 1] == "build"


def test_plan_records_and_replays_the_selected_upgrade(named: Registry) -> None:
    assert command(named, "--plan", "dev") == 0
    named.add_release()
    named.declarations["a"]["2"] = ("b>=1",)

    assert command(named, "--plan", "dev", "--upgrade-package", "a") == 0

    output = named.project.with_name("pylock.dev.toml")
    document = toml_io.load_path(output)
    assert {p["name"]: p["version"] for p in document["packages"]} == {
        "a": "2",
        "b": "1",
    }
    named.declarations["a"]["3"] = ("b>=1",)
    assert run(tuple(document["tool"]["nab"]["command-line"][1:])) == 0
    document = toml_io.load_path(output)
    assert {p["name"]: p["version"] for p in document["packages"]} == {
        "a": "3",
        "b": "1",
    }


@pytest.mark.parametrize("output", ['"-"', "3"])
def test_batch_refuses_outputs_that_are_not_files(named: Registry, output: str) -> None:
    named.project.write_text(
        named.project.read_text().replace(
            'groups=["test"]',
            f'groups=["test"]\noutput={output}',
        )
    )
    assert command(named, "--all-plans") == 1
    assert not named.coordinators


@pytest.fixture
def features(named: Registry) -> Registry:
    """Publish independent optional features through the normal resolver boundary."""
    named.declarations = {"runtime": {"1": ()}, "httpx": {"1": ()}, "rich": {"1": ()}}
    named.project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.10"\n'
        'dependencies=["runtime"]\n'
        '[project.optional-dependencies]\nhttp=["httpx"]\ncli=["rich"]\n'
        '[tool.nab]\nbuild-policy="never"\n'
        '[tool.nab.plans.http]\nextras=["http"]\n'
        '[tool.nab.plans.cli]\nextras=["cli"]\n'
    )
    return named


def test_feature_plans_record_and_validate_separate_extra_selections(
    features: Registry,
) -> None:
    assert command(features, "--all-plans") == 0
    for name, dependency in [("http", "httpx"), ("cli", "rich")]:
        document = toml_io.load_path(features.project.with_name(f"pylock.{name}.toml"))
        assert not document.get("extras")
        assert {package["name"] for package in document["packages"]} == {
            "runtime",
            dependency,
        }
    assert command(features, "--all-plans", "--locked") == 0
    assert command(features, "--plan", "http", "--reproduce") == 0


def test_user_selection_defaults_do_not_change_a_named_recipe(
    features: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NAB_EXTRAS", '["cli"]')
    monkeypatch.setenv("NAB_ALL_EXTRAS", "true")
    monkeypatch.setenv("NAB_GROUPS", '["missing"]')
    monkeypatch.setenv("NAB_ALL_GROUPS", "true")
    assert command(features, "--plan", "http") == 0
    document = toml_io.load_path(features.project.with_name("pylock.http.toml"))
    assert not document.get("extras")
    assert {package["name"] for package in document["packages"]} == {"runtime", "httpx"}


@pytest.mark.parametrize(
    "arguments",
    [("--groups", "test", "--all-groups"), ("--extras", "http", "--all-extras")],
)
def test_named_plans_refuse_conflicting_explicit_selection_controls(
    named: Registry,
    arguments: tuple[str, ...],
) -> None:
    assert command(named, "--plan", "dev", *arguments) == 1
    assert not named.coordinators


def test_a_shared_docs_group_works_without_runtime_or_backend_metadata(
    named: Registry,
) -> None:
    named.declarations["sphinx"] = {"1": ()}
    source = named.project.parent / "shared-tools"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname="tools"\ndynamic=["dependencies"]\n'
        '[build-system]\nrequires="unselected backend metadata"\n'
        '[dependency-groups]\ndocs=["sphinx"]\n'
    )
    with named.project.open("a") as file:
        file.write(
            '[tool.nab.input-sources.docs]\npath="shared-tools"\n'
            '[tool.nab.plans.docs]\ninputs.docs={groups=["docs"]}\n'
        )
    assert command(named, "--plan", "docs") == 0
    document = toml_io.load_path(named.project.with_name("pylock.docs.toml"))
    assert [package["name"] for package in document["packages"]] == ["sphinx"]
    assert command(named, "--plan", "docs", "--locked") == 0


def test_plain_requirements_can_supply_a_group_without_a_source_project(
    named: Registry,
) -> None:
    named.declarations["rich"] = {"1": ()}
    source = named.project.parent / "shared-config"
    source.mkdir()
    (source / "requirements.txt").write_text("rich\n")
    with named.project.open("a") as file:
        file.write(
            '[tool.nab.input-sources.tools]\npath="shared-config"\n'
            '[tool.nab.plans.tools]\ninputs.tools={requirements-files=["requirements.txt"]}\n'
        )
    assert command(named, "--plan", "tools") == 0
    document = toml_io.load_path(named.project.with_name("pylock.tools.toml"))
    assert [package["name"] for package in document["packages"]] == ["rich"]
    assert command(named, "--plan", "tools", "--locked") == 0


def test_plan_names_in_nab_toml_select_the_same_cli_plan(features: Registry) -> None:
    document = toml_io.load_path(features.project)
    plans = document["tool"]["nab"].pop("plans")
    features.project.write_text(toml_writer.dumps(document))
    config = features.project.with_name("nab.toml")
    config.write_text(toml_writer.dumps({"plans": plans}))

    assert command(features, "--plan", "http") == 0
    output = toml_io.load_path(features.project.with_name("pylock.http.toml"))
    assert not output.get("extras")
    assert {package["name"] for package in output["packages"]} == {"runtime", "httpx"}
    assert command(features, "--plan", "http", "--locked") == 0


@pytest.mark.parametrize("dynamic", [False, True])
def test_tool_plan_can_exclude_application_runtime(
    named: Registry, *, dynamic: bool
) -> None:
    document = toml_io.load_path(named.project)
    if dynamic:
        document["project"]["dynamic"] = ["dependencies"]
    else:
        document["project"]["dependencies"] = ["unavailable-runtime"]
    document["tool"]["nab"]["plans"]["dev"]["dependencies"] = False
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "dev") == 0
    lock = toml_io.load_path(named.project.with_name("pylock.dev.toml"))
    assert {p["name"] for p in lock["packages"]} == {"a", "b"}
    assert command(named, "--plan", "dev", "--locked") == 0


@pytest.mark.parametrize("dependencies", [True, False])
def test_build_plan_can_explicitly_select_runtime(
    named: Registry, dependencies: bool
) -> None:
    document = toml_io.load_path(named.project)
    named.declarations["runtime"] = {"1": ()}
    document["project"]["dependencies"] = ["runtime"]
    document["tool"]["nab"]["plans"]["build"]["dependencies"] = dependencies
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "build") == 0
    lock = toml_io.load_path(named.project.with_name("pylock.build.toml"))
    assert {p["name"] for p in lock["packages"]} == (
        {"b", "runtime"} if dependencies else {"b"}
    )
    assert command(named, "--plan", "build", "--locked") == 0


def test_invalid_runtime_selection_is_rejected(named: Registry) -> None:
    document = toml_io.load_path(named.project)
    document["tool"]["nab"]["plans"]["dev"]["dependencies"] = "false"
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "dev") == 1
    assert not named.coordinators


def test_separate_plans_lock_incompatible_tool_environments(named: Registry) -> None:
    document = toml_io.load_path(named.project)
    named.declarations = {"a": {"1": ("b==1",)}, "b": {"1": (), "2": ()}}
    document["dependency-groups"]["release"] = ["b==2"]
    document["tool"]["nab"]["plans"] = {
        "test": {"groups": ["test"], "dependencies": False},
        "release": {"groups": ["release"], "dependencies": False},
    }
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--all-plans") == 0
    for plan, expected in [("test", {"a": "1", "b": "1"}), ("release", {"b": "2"})]:
        lock = Pylock.from_dict(
            toml_io.load_path(named.project.with_name(f"pylock.{plan}.toml"))
        )
        assert {p.name: str(p.version) for p, _ in lock.select()} == expected
    assert command(named, "--all-plans", "--locked") == 0


def test_tool_plan_ignores_default_groups_and_detects_runtime_selection_changes(
    named: Registry,
) -> None:
    document = toml_io.load_path(named.project)
    named.declarations = {
        "runtime": {"1": ()},
        "tool": {"1": ()},
        "bootstrap": {"1": ()},
    }
    document["project"]["dependencies"] = ["runtime"]
    document["dependency-groups"] = {"lint": ["tool"], "bootstrap": ["bootstrap"]}
    document["tool"]["nab"]["default-groups"] = ["bootstrap"]
    document["tool"]["nab"]["plans"]["dev"] = {
        "groups": ["lint"],
        "dependencies": False,
    }
    named.project.write_text(toml_writer.dumps(document))

    assert command(named, "--plan", "dev") == 0
    output = named.project.with_name("pylock.dev.toml")
    saved = output.read_bytes()
    assert {p["name"] for p in toml_io.load_path(output)["packages"]} == {
        "tool",
    }
    assert command(named, "--plan", "dev", "--locked") == 0

    document["tool"]["nab"]["plans"]["dev"]["dependencies"] = True
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "dev", "--locked") == 1
    assert output.read_bytes() == saved
    assert command(named, "--plan", "dev") == 0
    assert {p["name"] for p in toml_io.load_path(output)["packages"]} == {
        "tool",
        "runtime",
    }


def test_complete_plans_install_their_selection_without_installer_flags(
    named: Registry,
) -> None:
    assert command(named, "--plan", "dev") == 0
    lock = Pylock.from_dict(
        toml_io.load_path(named.project.with_name("pylock.dev.toml"))
    )
    assert {p.name for p, _ in lock.select()} == {"a", "b"}
    assert not lock.dependency_groups


def test_complete_plan_refuses_declared_alternatives_before_resolving(
    named: Registry,
) -> None:
    document = toml_io.load_path(named.project)
    document["tool"]["nab"]["conflicts"] = [[{"group": "test"}, {"group": "release"}]]
    document["tool"]["nab"]["plans"]["dev"]["groups"] = ["test", "release"]
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "dev") == 1
    assert not named.coordinators
    document["tool"]["nab"]["plans"]["dev"]["groups"] = ["test"]
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "dev") == 0
    lock = Pylock.from_dict(
        toml_io.load_path(named.project.with_name("pylock.dev.toml"))
    )
    assert {p.name for p, _ in lock.select()} == {"a", "b"}


def test_complete_feature_plan_binds_extra_markers_for_default_install(
    features: Registry,
) -> None:
    document = toml_io.load_path(features.project)
    document["project"]["optional-dependencies"]["http"] = [
        "httpx; extra == 'http'",
        "missing; extra == 'other'",
    ]
    features.project.write_text(toml_writer.dumps(document))
    assert command(features, "--plan", "http") == 0
    lock = Pylock.from_dict(
        toml_io.load_path(features.project.with_name("pylock.http.toml"))
    )
    assert {p.name for p, _ in lock.select()} == {"runtime", "httpx"}
    assert command(features, "--plan", "http", "--locked") == 0


def test_named_plan_selects_its_own_build_roots(
    named: Registry,
) -> None:
    document = toml_io.load_path(named.project)
    named.declarations["runtime"] = {"1": ()}
    document["project"]["dependencies"] = ["runtime"]
    document["dependency-groups"]["test"] = []
    document["tool"]["nab"].update({"base-group": "runtime", "build-group": "backend"})
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "dev") == 0
    lock = Pylock.from_dict(
        toml_io.load_path(named.project.with_name("pylock.dev.toml"))
    )
    assert {p.name for p, _ in lock.select()} == {"runtime"}
    assert command(named, "--plan", "dev", "--locked") == 0


def test_named_plan_refuses_partial_extras_but_still_locks_runtime(
    features: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert command(features, "--plan", "http") == 0
    output = features.project.with_name("pylock.http.toml")
    saved = output.read_bytes()
    document = toml_io.load_path(features.project)
    document["project"]["dynamic"] = ["optional-dependencies"]
    features.project.write_text(toml_writer.dumps(document))

    assert command(features, "--plan", "http", "--locked") == 1
    assert "optional-dependencies" in capsys.readouterr().err
    assert output.read_bytes() == saved
    assert command(features, "--plan", "http") == 1
    assert output.read_bytes() == saved

    del document["tool"]["nab"]["plans"]["http"]["extras"]
    features.project.write_text(toml_writer.dumps(document))
    assert command(features, "--plan", "http") == 0
    assert {pkg["name"] for pkg in toml_io.load_path(output)["packages"]} == {"runtime"}


@pytest.mark.parametrize("build", [False, True])
def test_complete_plan_selects_extras_independently_of_runtime(
    features: Registry, *, build: bool
) -> None:
    document = toml_io.load_path(features.project)
    document["project"].pop("dependencies")
    document["project"]["dynamic"] = ["dependencies"]
    document["build-system"] = {"requires": ["rich"]}
    document["tool"]["nab"]["plans"]["http"].update(
        {"dependencies": False, "build-requirements": build}
    )
    features.project.write_text(toml_writer.dumps(document))
    assert command(features, "--plan", "http") == 0
    lock = Pylock.from_dict(
        toml_io.load_path(features.project.with_name("pylock.http.toml"))
    )
    assert {p.name for p, _ in lock.select()} == (
        {"httpx", "rich"} if build else {"httpx"}
    )
    assert command(features, "--plan", "http", "--locked") == 0


def test_unknown_input_leaves_existing_lock_in_place(named: Registry) -> None:
    assert command(named, "--plan", "dev") == 0
    path = named.project.with_name("pylock.dev.toml")
    saved = path.read_bytes()
    with named.project.open("a") as file:
        file.write('[tool.nab.plans.dev.inputs.missing]\ngroups=["test"]\n')
    assert command(named, "--plan", "dev") == 1
    assert path.read_bytes() == saved


def test_batch_uses_each_plans_format(
    named: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    with named.project.open("a") as stream:
        stream.write('format="requirements-without-hashes"\n')

    build = named.project.with_name("build.requirements.txt")
    assert command(named, "--all-plans") == 0
    assert build.read_text().splitlines() == ["b==1"]
    assert toml_io.load_path(named.project.with_name("pylock.dev.toml"))["packages"]

    monkeypatch.setenv("NAB_FORMAT", "requirements")
    assert command(named, "--all-plans") == 0
    assert "--hash=" in build.read_text()

    assert command(named, "--all-plans", "--format", "pylock") == 0
    assert toml_io.load_path(named.project.with_name("pylock.build.toml"))["packages"]


def test_declared_format_collision_is_checked_before_resolution(
    named: Registry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    named.project.write_text(
        '[tool.nab.plans.dev]\nformat="requirements"\n'
        '[tool.nab.plans.build]\noutput="dev.requirements.txt"\n'
    )

    assert command(named, "--all-plans") == 1
    assert not named.coordinators
    assert "both write" in capsys.readouterr().err


@pytest.mark.parametrize("format_name", ["pdm", "poetry", "uv"])
def test_project_lock_plan_default_name_and_stdout(
    named: Registry, capsys: pytest.CaptureFixture[str], format_name: str
) -> None:
    with named.project.open("a") as file:
        file.write(f'format="{format_name}"\n')

    assert command(named, "--plan", "build") == 0
    output = named.project.with_name(f"build.{format_name}.lock")
    document = toml_io.load_path(output)
    assert {p["name"] for p in document["package"]} == (
        {"app", "b"} if format_name == "uv" else {"b"}
    )
    capsys.readouterr()

    assert command(named, "--plan", "build", "--output", "-") == 0
    stdout = toml_io.loads(capsys.readouterr().out)
    # Each invocation records its own command line and timestamp.
    assert (
        stdout.pop("tool")["nab"]["solution"] == document.pop("tool")["nab"]["solution"]
    )
    assert stdout == document


@pytest.mark.parametrize("format_name", ["pdm", "poetry", "uv"])
def test_native_saved_plan_checks_reuse_and_upgrades(
    named: Registry, format_name: str
) -> None:
    with named.project.open("a") as stream:
        stream.write(f'format="{format_name}"\n')
    args = ("--plan", "build")
    output = named.project.with_name(f"build.{format_name}.lock")
    assert command(named, *args) == 0
    saved = output.read_bytes()
    fetches = len(named.coordinators)

    # A consistency check and a reuse hit do not open a resolver transport.
    assert command(named, *args, "--locked") == 0
    assert command(named, *args, "--lock-policy", "reuse") == 0
    assert len(named.coordinators) == fetches
    assert command(named, *args, "--reproduce") == 0
    assert output.read_bytes() == saved

    named.add_release()
    assert command(named, *args, "--reproduce") == 1
    assert output.read_bytes() == saved

    assert command(named, *args, "--lock-policy", "prefer-existing") == 0

    def pin() -> str:
        return next(
            row["version"]
            for row in toml_io.load_path(output)["package"]
            if row["name"] == "b"
        )

    assert pin() == "1"
    assert command(named, *args, "--upgrade-package", "b") == 0
    assert pin() == "2"
    assert command(named, *args, "--locked") == 0

    output.write_text(output.read_text().replace('version = "2"', 'version = "3"', 1))
    assert command(named, *args, "--locked") == 1


@pytest.mark.parametrize("format_name", ["uv", "poetry", "pdm"])
def test_native_default_project_path_checks_the_same_lock(
    registry: Registry, monkeypatch: pytest.MonkeyPatch, format_name: str
) -> None:
    monkeypatch.chdir(registry.project.parent)
    args = ("--format", format_name)
    assert command(registry, *args) == 0
    path = registry.project.with_name(f"{format_name}.lock")
    previous = path.read_bytes()
    assert command(registry, *args, "--locked") == 0
    assert command(registry, *args, "--reproduce") == 0
    assert path.read_bytes() == previous


@pytest.mark.parametrize("format_name", ["pdm", "poetry", "uv", "pylock"])
def test_lock_group_uses_extras_from_the_project(
    registry: Registry, format_name: str
) -> None:
    registry.declarations["example"] = {"1": ()}
    registry.project.write_text(
        '[project]\nname="example"\nversion="2"\n'
        '[project.optional-dependencies]\nchecks=["b"]\n'
        '[dependency-groups]\ntest=["example[checks]"]\n',
        encoding="utf-8",
    )
    filename = "pylock.toml" if format_name == "pylock" else f"{format_name}.lock"
    output = registry.project.with_name(filename)
    args = ("--format", format_name, "--groups", "test", "--output", str(output))

    assert command(registry, *args) == 0
    assert command(registry, *args, "--locked") == 0

    lock = toml_io.load_path(output)
    rows = lock["packages" if format_name == "pylock" else "package"]
    if format_name == "uv":
        dependency, root = rows
        assert dependency["name"] == "b"
        assert root["dev-dependencies"]["test"] == [{"name": "b"}]
    else:
        (row,) = rows
        assert row["name"] == "b"
        if format_name != "pylock":
            assert row["groups"] == ["test"]

    document = registry.project.read_text().replace('checks=["b"]', 'checks=["a"]')
    registry.project.write_text(document, encoding="utf-8")
    assert command(registry, *args, "--locked") == 1


@pytest.mark.parametrize("first", ["uv", "pylock"])
def test_two_formats_share_one_resolve_and_keep_separate_provenance(
    named: Registry, first: str
) -> None:
    formats = (first, "uv" if first == "pylock" else "pylock")
    document = toml_io.load_path(named.project)
    plans = {name: {"format": name, "groups": ["test"]} for name in formats}
    # Separate equivalent plans with a different selection to exercise batch lifetime.
    document["tool"]["nab"]["plans"] = {
        first: plans[first],
        "other": {"groups": ["release"]},
        formats[1]: plans[formats[1]],
    }
    named.project.write_text(toml_writer.dumps(document))

    with patch.object(
        resolve, "resolve_with_coordinator", wraps=resolve.resolve_with_coordinator
    ) as solves:
        assert command(named, "--all-plans", "--no-cache") == 0

    assert solves.call_count == 2
    assert len(named.coordinators) == 1
    uv = toml_io.load_path(named.project.with_name("uv.uv.lock"))
    pylock = toml_io.load_path(named.project.with_name("pylock.pylock.toml"))
    (a,) = [row for row in uv["package"] if row["name"] == "a"]
    assert a["dependencies"] == [{"name": "b"}]
    assert {row["name"] for row in pylock["packages"]} == {"a", "b"}
    for name, output in (("uv", uv), ("pylock", pylock)):
        arguments = output["tool"]["nab"]["command-line"]
        assert arguments[arguments.index("--plan") + 1] == name
        assert command(named, "--plan", name, "--locked") == 0
        assert command(named, "--plan", name, "--reproduce") == 0


def test_batch_respects_each_outputs_saved_preferences(named: Registry) -> None:
    document = toml_io.load_path(named.project)
    document["tool"]["nab"]["plans"] = {
        name: {"groups": ["release"], "format": fmt}
        for name, fmt in (("first", "pylock"), ("second", "uv"))
    }
    named.project.write_text(toml_writer.dumps(document))
    assert command(named, "--plan", "first") == 0
    named.add_release()
    assert command(named, "--plan", "second") == 0

    assert command(named, "--all-plans", "--lock-policy", "prefer-existing") == 0

    first = toml_io.load_path(named.project.with_name("pylock.first.toml"))
    second = toml_io.load_path(named.project.with_name("second.uv.lock"))
    assert first["packages"][0]["version"] == "1"
    assert (
        next(row["version"] for row in second["package"] if row["name"] == "b") == "2"
    )


def test_same_selection_respects_each_outputs_upload_cutoff(named: Registry) -> None:
    document = toml_io.load_path(named.project)
    document["tool"]["nab"]["uploaded-prior-to"] = "P7D"
    document["tool"]["nab"]["plans"] = {
        name: {"groups": ["release"], "format": fmt}
        for name, fmt in (("first", "pylock"), ("second", "uv"))
    }
    named.project.write_text(toml_writer.dumps(document))
    named.upload_time = "2020-01-01T00:00:00Z"
    named.add_release()
    named.upload_times["b", "2"] = "2022-01-01T00:00:00Z"
    assert command(named, "--all-plans") == 0

    # Re-lock each file with its own original seven-day window.
    first = named.project.with_name("pylock.first.toml")
    second = named.project.with_name("second.uv.lock")
    for path, year in ((first, 2021), (second, 2023)):
        saved = toml_io.load_path(path)
        anchor = saved["tool"]["nab"]["created-at"]
        saved["tool"]["nab"]["created-at"] = anchor.replace(year=year, month=6, day=1)
        path.write_text(toml_writer.dumps(saved))

    assert command(named, "--all-plans") == 0
    assert toml_io.load_path(first)["packages"][0]["version"] == "1"
    packages = toml_io.load_path(second)["package"]
    assert next(row["version"] for row in packages if row["name"] == "b") == "2"


@pytest.mark.parametrize(
    ("format_name", "legacy", "groups", "warning"),
    [
        ("uv", "", "", False),
        ("uv", "[tool.uv]\ndev-dependencies=[]\n", "", False),
        ("uv", '[tool.uv]\ndev-dependencies=["pytest"]\n', "", False),
        ("uv", '[tool.uv]\ndev-dependencies=["pytest"]\n', 'dev=["ruff"]\n', False),
        (
            "uv",
            '[tool.uv]\ndev-dependencies=["b", "A >= 1"]\n',
            'DEV=[{include-group="tools"}, "extra"]\ntools=["a>=1", "b"]\n',
            False,
        ),
        ("pdm", '[tool.pdm.dev-dependencies]\ndev=["pytest"]\n', "", True),
        (
            "pdm",
            '[tool.pdm.dev-dependencies]\nDev_Tools=["pytest>=7"]\nempty=[]\n',
            'dev-tools=["pytest>=7"]\n',
            False,
        ),
        (
            "pdm",
            '[tool.pdm.dev-dependencies]\ndev=["pytest>=7"]\n',
            'dev=["pytest>=8"]\n',
            True,
        ),
        (
            "pdm",
            '[tool.pdm.dev-dependencies]\ndev=["-e file:///example"]\n',
            'dev=["pytest"]\n',
            True,
        ),
        (
            "pdm",
            '[tool.pdm.dev-dependencies]\ndev=[{include-group="tools"}]\n',
            'dev=["pytest"]\ntools=["pytest"]\n',
            False,
        ),
        (
            "poetry",
            '[tool.poetry.dev-dependencies]\npytest="*"\n',
            'dev=["pytest"]\n',
            False,
        ),
        (
            "poetry",
            '[tool.poetry.dev-dependencies]\npytest="^7.1"\n',
            'dev=["pytest<8,>=7.1"]\n',
            False,
        ),
        (
            "poetry",
            '[tool.poetry.dev-dependencies]\ntools="^0.0.2"\n',
            'dev=["tools>=0.0.2,<0.0.3"]\n',
            False,
        ),
        (
            "poetry",
            '[tool.poetry.dev-dependencies]\ntools="~1!2.3"\n',
            'dev=["tools>=1!2.3,<1!2.4"]\n',
            False,
        ),
        (
            "poetry",
            '[tool.poetry.dev-dependencies]\ntools="~=2.1"\n',
            'dev=["tools~=2.1"]\n',
            False,
        ),
        (
            "poetry",
            (
                "[tool.poetry.dev-dependencies]\n"
                'tool={version="1.2",extras=["cli"],markers="sys_platform == \'win32\'"}\n'
            ),
            "dev=[\"tool[cli]==1.2; sys_platform == 'win32'\"]\n",
            False,
        ),
        (
            "poetry",
            '[tool.poetry.dev-dependencies]\ntool={path="../tool"}\n',
            'dev=["tool"]\n',
            True,
        ),
        (
            "poetry",
            '[tool.poetry]\ndev-dependencies=["pytest"]\n',
            'dev=["pytest"]\n',
            True,
        ),
        ("uv", '[tool.pdm.dev-dependencies]\ndev=["pytest"]\n', "", False),
        ("pdm", '[tool.uv]\ndev-dependencies=["pytest"]\n', "", False),
        ("pylock", '[tool.uv]\ndev-dependencies=["pytest"]\n', "", False),
    ],
)
def test_native_lock_warns_about_unmatched_legacy_groups(
    registry: Registry,
    capsys: pytest.CaptureFixture[str],
    format_name: str,
    legacy: str,
    groups: str,
    warning: bool,
) -> None:
    with registry.project.open("a", encoding="utf-8") as stream:
        if groups:
            stream.write("[dependency-groups]\n" + groups)
        stream.write(legacy)
    original = registry.project.read_bytes()

    arguments = ("--format", format_name, "--output", "-")
    assert command(registry, *arguments) == 0
    assert "requirements without a match" not in capsys.readouterr().err

    opt_in = {
        "uv": ("--setting", "project.import-uv-packages=true"),
        "pdm": ("--setting", "project.import-pdm-settings=true"),
        "poetry": ("--setting", "project.import-poetry-settings=true"),
    }.get(format_name, ())
    assert command(registry, *arguments, *opt_in) == 0

    captured = capsys.readouterr()
    if warning:
        assert f"warning: tool.{format_name}.dev-dependencies" in captured.err
        assert "move the requirements to [dependency-groups].dev" in captured.err
        assert "--groups dev" in captured.err
    else:
        assert ".dev-dependencies has requirements without a match" not in captured.err
    assert "requirements without a match" not in captured.out
    assert registry.project.read_bytes() == original


def test_legacy_group_warning_follows_effective_plan_formats(
    named: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    with named.project.open("a", encoding="utf-8") as stream:
        stream.write(
            'format="pdm"\n[tool.nab.plans.build.settings]\nimport-pdm-settings=true\n'
            '[tool.nab.plans.pdm]\nformat="pdm"\n[tool.nab.plans.pdm.settings]\n'
            "import-pdm-settings=true\nimport-poetry-settings=true\n"
            '[tool.pdm.dev-dependencies]\nDev_Tools=["pytest"]\n'
            '[tool.poetry.dev-dependencies]\npytest="*"\n'
        )

    assert command(named, "--all-plans") == 0

    output = capsys.readouterr().err
    assert output.count("warning: tool.pdm.dev-dependencies") == 1
    assert "[dependency-groups].dev-tools" in output
    assert "warning: tool.poetry.dev-dependencies" not in output

    assert command(named, "--plan", "pdm", "--format", "poetry") == 0

    output = capsys.readouterr().err
    assert "warning: tool.poetry.dev-dependencies" in output
    assert "warning: tool.pdm.dev-dependencies" not in output


def test_native_lock_without_tool_tables(
    registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    registry.project.write_text('[project]\nname="app"\nversion="1"\n')

    assert command(registry, "--format", "uv", "--output", "-") == 0

    assert "dev-dependencies" not in capsys.readouterr().err


def test_advisory_project_read_failure_does_not_abort_a_lock(
    registry: Registry,
) -> None:
    document = toml_io.load_path(registry.project)

    with patch(
        "nab._commands.lock.read_input_document",
        side_effect=[OSError("unreadable"), document],
    ):
        assert (
            command(
                registry,
                "--format",
                "pdm",
                "--output",
                "-",
                "--setting",
                "project.import-pdm-settings=true",
            )
            == 0
        )


@pytest.mark.parametrize(
    ("format_name", "configuration", "field"),
    [
        pytest.param("pdm", "[tool]\npdm=[]\n", "[tool.pdm]", id="pdm-table"),
        pytest.param(
            "pdm",
            "[tool.pdm.resolution]\nexclude-newer = 2026-01-01\n",
            "PDM content hash",
            id="pdm-date",
        ),
        pytest.param(
            "poetry",
            "[tool.poetry.dependencies]\ndemo = 12:30:00\n",
            "Poetry content hash",
            id="poetry-time",
        ),
        pytest.param(
            "poetry", "[tool]\npoetry=[]\n", "[tool.poetry]", id="poetry-table"
        ),
        pytest.param(
            "poetry",
            '[[tool.poetry.source]]\nname="primary"\nurl=42\n',
            "tool.poetry.source[1]",
            id="poetry-url",
        ),
    ],
)
def test_malformed_native_settings_preserve_the_previous_lock(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    format_name: str,
    configuration: str,
    field: str,
) -> None:
    project = tmp_path / "pyproject.toml"
    lock = tmp_path / f"{format_name}.lock"
    declaration = '[project]\nname = "app"\nversion = "1"\ndependencies = []\n'
    arguments = (
        "lock",
        str(project),
        "--offline",
        "--no-cache",
        "--format",
        format_name,
        "--output",
        str(lock),
    )
    project.write_text(declaration, encoding="utf-8")
    assert run(arguments) == 0
    original = lock.read_bytes()
    capsys.readouterr()

    project.write_text(declaration + configuration, encoding="utf-8")

    assert run((*arguments, "--locked")) == 0
    assert run((*arguments, "--reproduce")) == 0
    assert field not in capsys.readouterr().err

    opt_in = ("--setting", f"project.import-{format_name}-settings=true")
    assert (
        run(
            (
                "lock",
                str(project),
                "--offline",
                "--no-cache",
                "--format",
                "pylock",
                "--output",
                str(tmp_path / "pylock.toml"),
                *opt_in,
            )
        )
        == 0
    )

    assert run((*arguments, *opt_in)) == 1
    assert field in capsys.readouterr().err
    assert lock.read_bytes() == original


@pytest.mark.parametrize(
    ("format_name", "settings"),
    [
        ("pdm", "[tool.pdm.resolution]\nrespect-source-order = true\n"),
        ("poetry", '[tool.poetry.dependencies]\npython = "*"\n'),
    ],
)
def test_native_lock_freshness_uses_only_opted_in_settings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], format_name: str, settings: str
) -> None:
    project = tmp_path / "pyproject.toml"
    lock = tmp_path / f"{format_name}.lock"
    declaration = '[project]\nname = "app"\nversion = "1"\ndependencies = []\n'
    arguments = (
        "lock",
        str(project),
        "--offline",
        "--no-cache",
        "--format",
        format_name,
        "--output",
        str(lock),
    )
    project.write_text(declaration, encoding="utf-8")
    assert run(arguments) == 0

    project.write_text(declaration + settings, encoding="utf-8")
    assert run((*arguments, "--locked")) == 0

    opt_in = tmp_path / "nab.toml"
    opt_in.write_text(f"import-{format_name}-settings = true\n", encoding="utf-8")
    assert run((*arguments, "--locked")) == 1
    assert run(arguments) == 0
    assert run((*arguments, "--locked")) == 0
    assert run((*arguments, "--reproduce")) == 0
    assert run((*arguments, "--lock-policy", "reuse")) == 0
    assert "Reused consistent lockfile" in capsys.readouterr().err

    project.write_text(declaration, encoding="utf-8")

    assert run((*arguments, "--locked")) == 1
    assert run((*arguments, "--lock-policy", "reuse")) == 0
    assert "Reused consistent lockfile" not in capsys.readouterr().err


def test_uv_package_type_and_freshness_use_nab_settings(registry: Registry) -> None:
    native = registry.project.read_text(encoding="utf-8")
    registry.project.write_text(
        native + "\n[tool.uv]\npackage=false\n", encoding="utf-8"
    )
    configuration = registry.project.with_name("nab.toml")
    configuration.write_text("[uv-packages]\nExample=true\n", encoding="utf-8")
    output = registry.project.with_name("uv.lock")
    args = ("--format", "uv", "--output", str(output))

    assert command(registry, *args) == 0
    root = next(
        row for row in toml_io.load_path(output)["package"] if row["name"] == "example"
    )
    assert root["source"] == {"editable": "."}

    registry.project.write_text(
        native + "\n[tool.uv]\npackage=true\n", encoding="utf-8"
    )

    assert command(registry, *args, "--locked") == 0

    configuration.write_text("[uv-packages]\nExample=false\n", encoding="utf-8")

    assert command(registry, *args, "--locked") == 1
    assert command(registry, *args) == 0
    root = next(
        row for row in toml_io.load_path(output)["package"] if row["name"] == "example"
    )
    assert root["source"] == {"virtual": "."}


def test_uv_package_choices_do_not_invalidate_a_pylock(registry: Registry) -> None:
    configuration = registry.project.with_name("nab.toml")
    configuration.write_text("[uv-packages]\nexample=true\n", encoding="utf-8")
    args = ("--output", str(registry.project.with_name("pylock.toml")))

    assert command(registry, *args) == 0

    configuration.write_text("[uv-packages]\nexample=false\n", encoding="utf-8")

    assert command(registry, *args, "--locked") == 0


def test_uv_import_uses_the_opt_in_for_output_and_freshness(registry: Registry) -> None:
    manifest = registry.project.read_text(encoding="utf-8")
    registry.project.write_text(
        manifest + "\n[tool.uv]\npackage=true\n", encoding="utf-8"
    )
    output = registry.project.with_name("uv.lock")
    uv = ("--format", "uv", "--output", str(output))
    opt_in = ("--setting", "project.import-uv-packages=true")

    assert command(registry, *uv) == 0
    root = next(
        row for row in toml_io.load_path(output)["package"] if row["name"] == "example"
    )
    assert root["source"] == {"virtual": "."}

    assert command(registry, *uv, *opt_in) == 0
    root = next(
        row for row in toml_io.load_path(output)["package"] if row["name"] == "example"
    )
    assert root["source"] == {"editable": "."}
    assert command(registry, *uv, *opt_in, "--locked") == 0

    registry.project.write_text(
        manifest + "\n[tool.uv]\npackage=false\n", encoding="utf-8"
    )

    assert command(registry, *uv, *opt_in, "--locked") == 1


@pytest.mark.parametrize("manual", ["", "example=true\n"])
def test_uv_package_import_and_manual_table_are_exclusive(
    registry: Registry, capsys: pytest.CaptureFixture[str], manual: str
) -> None:
    configuration = registry.project.with_name("nab.toml")
    configuration.write_text(
        "import-uv-packages=true\n[uv-packages]\n" + manual, encoding="utf-8"
    )
    output = registry.project.with_name("uv.lock")

    assert command(registry, "--format", "uv", "--output", str(output)) == 1

    assert "choose import-uv-packages or uv-packages" in capsys.readouterr().err
    assert not output.exists()


def test_uv_package_import_is_only_read_for_uv_output(
    registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    with registry.project.open("a", encoding="utf-8") as stream:
        stream.write('\n[tool.uv]\npackage="invalid"\n')
    configuration = registry.project.with_name("nab.toml")
    configuration.write_text("import-uv-packages=true\n", encoding="utf-8")
    pylock = registry.project.with_name("pylock.toml")
    uv = registry.project.with_name("uv.lock")

    assert command(registry, "--format", "pylock", "--output", str(pylock)) == 0
    assert command(registry, "--format", "uv", "--output", str(uv)) == 1

    assert "tool.uv.package must be a boolean" in capsys.readouterr().err
