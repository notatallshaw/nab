"""Install the native lock written by a plan using the consumer's CLI."""

from __future__ import annotations

import os
import subprocess
import sys
import venv
from pathlib import Path

import pytest

from nab.cli import run
from nab_provider.testing import make_metadata

from ._local_artifacts import make_wheel_archive, publish_artifacts

_INSTALL_CHECKS = str(Path(__file__).with_name("native_install_checks.py"))


class _Consumer:
    """Run one native tool and inspect its installs in an isolated project."""

    def __init__(self, name: str, root: Path) -> None:
        location = os.environ.get("LOCKFILE_CONSUMER_ENVS")
        if not location:
            pytest.skip("set LOCKFILE_CONSUMER_ENVS to run native lockfile tests")

        self.root = root
        self.name = name

        # Resolve before changing into the test project.
        environment = Path(location).resolve() / name
        scripts = "Scripts" if os.name == "nt" else "bin"
        suffix = ".exe" if os.name == "nt" else ""
        self.tool = environment / scripts / f"{name}{suffix}"
        self.python = root / ".venv" / scripts / f"python{suffix}"
        self.env = {
            **os.environ,
            "UV_CACHE_DIR": str(root / "cache" / "uv"),
            "UV_PYTHON_DOWNLOADS": "never",
            "POETRY_VIRTUALENVS_IN_PROJECT": "true",
            "PDM_CHECK_UPDATE": "false",
            "PDM_IGNORE_ACTIVE_VENV": "1",
            "XDG_STATE_HOME": str(root / "state"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_CONFIG_HOME": str(root / "config"),
            "XDG_DATA_HOME": str(root / "data"),
        }
        if name == "poetry":
            self.env["VIRTUAL_ENV"] = str(root / ".venv")

    def run(
        self, command: str, *args: str | Path, python: str | Path = sys.executable
    ) -> None:
        options = (
            ("--frozen", "--offline", "--python", python) if self.name == "uv" else ()
        )
        subprocess.run(  # noqa: S603 - fixed commands for the installed lock reader
            [self.tool, command, *options, *args],
            cwd=self.root,
            env=self.env,
            check=True,
            timeout=60,
        )

    def check(self, *args: str, timeout: int = 20) -> None:
        subprocess.run(  # noqa: S603 - inspect the fixture in its own interpreter
            [self.python, "-I", _INSTALL_CHECKS, *args],
            cwd=self.root,
            env=self.env,
            check=True,
            timeout=timeout,
        )


@pytest.fixture
def uv(tmp_path: Path) -> _Consumer:
    return _Consumer("uv", tmp_path)


def _publish_wheels(tmp_path: Path) -> Path:
    """Publish two installable local wheels with a transitive dependency."""
    wheels = tmp_path / "wheels"
    for name, requirements in (("nativeleaf", ()), ("nativeroot", ("nativeleaf==1",))):
        filename = f"{name}-1-py3-none-any.whl"
        metadata = make_metadata(name, "1", *requirements)
        archive = make_wheel_archive(name, "1", metadata, "py3-none-any")
        publish_artifacts(wheels, name, {filename: archive})

    return wheels


def _native_project(tmp_path: Path, format_name: str) -> Path:
    wheels = _publish_wheels(tmp_path)
    project = tmp_path / "pyproject.toml"
    project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.10"\n'
        'dependencies=[]\n[dependency-groups]\ntools=["nativeroot"]\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl="{wheels.as_uri()}"\n'
        '[tool.nab.plans.install]\ngroups=["tools"]\n'
        f'format="{format_name}"\noutput="{format_name}.lock"\n'
    )
    return project


@pytest.mark.parametrize(
    ("format_name", "tool_settings"),
    [
        pytest.param("pdm", "", id="pdm"),
        pytest.param("poetry", "", id="poetry"),
        pytest.param("uv", "", id="uv"),
        pytest.param(
            "pdm",
            '[tool.pdm.dev-dependencies]\ntools = ["nativeroot"]\n',
            id="pdm-import",
        ),
        pytest.param(
            "poetry",
            '[tool.poetry.dependencies]\npython = ">=3.10"\n',
            id="poetry-import",
        ),
    ],
)
def test_native_tool_installs_plan_and_transitive_dependency(
    tmp_path: Path, format_name: str, tool_settings: str
) -> None:
    consumer = _Consumer(format_name, tmp_path)
    native_project = _native_project(tmp_path, format_name)
    if tool_settings:
        with native_project.open("a", encoding="utf-8") as project:
            project.write(f"\n[tool.nab]\nimport-{format_name}-settings = true\n")
            project.write(tool_settings)

    assert run(("lock", str(native_project), "--plan", "install", "--no-cache")) == 0
    output = tmp_path / f"{format_name}.lock"
    saved = output.read_bytes()

    venv.EnvBuilder(symlinks=os.name != "nt").create(tmp_path / ".venv")
    if format_name == "pdm":
        consumer.run("use", "-f", consumer.python)
        consumer.run("lock", "--check")
        consumer.run("sync", "--no-self")
    elif format_name == "uv":
        consumer.run("sync", python=consumer.python)
    else:
        consumer.run("check", "--lock")
        consumer.run("sync", "--no-root")

    consumer.check("versions", "nativeroot", "1", "nativeleaf", "1", timeout=10)

    assert output.read_bytes() == saved


def test_uv_runs_a_script_from_nabs_lock(uv: _Consumer) -> None:
    # The script must use its own lock beside a project with a separate plan.
    project = _native_project(uv.root, "uv")
    wheels = uv.root / "wheels"
    script = project.with_name("demo.py")
    script.write_text(
        '# /// script\n# requires-python = ">=3.10"\n# dependencies = ["nativeroot"]\n'
        f'# [[tool.nab.indexes]]\n# name = "local"\n# url = "{wheels.as_uri()}"\n# ///\n'
        "import nativeroot, nativeleaf\n"
        "assert nativeroot.__version__ == nativeleaf.__version__ == '1'\n"
    )

    assert run(("lock", "--script", str(script), "--format", "uv", "--no-cache")) == 0
    lockfile = script.with_name("demo.py.lock")
    saved = lockfile.read_bytes()

    uv.run("run", "--script", script)

    assert lockfile.read_bytes() == saved


def test_uv_selects_each_conflicting_extra(uv: _Consumer) -> None:
    wheels = uv.root / "wheels"
    files = {}
    for version in ("1", "2"):
        filename = f"nativechoice-{version}-py3-none-any.whl"
        files[filename] = make_wheel_archive(
            "nativechoice",
            version,
            make_metadata("nativechoice", version),
            "py3-none-any",
        )
    publish_artifacts(wheels, "nativechoice", files)

    project = uv.root / "pyproject.toml"
    project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.10"\n'
        '[project.optional-dependencies]\ncpu=["nativechoice==1"]\ngpu=["nativechoice==2"]\n'
        '[tool.nab]\nconflicts=[[{extra="cpu"}, {extra="gpu"}]]\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl="{wheels.as_uri()}"\n'
    )
    output = uv.root / "uv.lock"
    args = (
        "lock",
        str(project),
        "--format",
        "uv",
        "--all-extras",
        "--no-cache",
        "--output",
        str(output),
    )

    assert run(args) == 0
    saved = output.read_bytes()

    # Both runs must select from the same unmodified lock.
    for extra, version in (("cpu", "1"), ("gpu", "2")):
        uv.run(
            "run",
            "--extra",
            extra,
            "python",
            "-I",
            _INSTALL_CHECKS,
            "versions",
            "nativechoice",
            version,
        )

    assert output.read_bytes() == saved


def test_uv_installs_dependencies_of_omitted_workspace_members(uv: _Consumer) -> None:
    project = uv.root
    wheels = _publish_wheels(project)
    native_project = project / "pyproject.toml"
    member = project / "member"
    member.mkdir()
    (member / "pyproject.toml").write_text(
        '[project]\nname="member"\nversion="1"\n[project.optional-dependencies]\nbundle=["member[install]"]\ninstall=["nativeleaf"]\n',
        encoding="utf-8",
    )
    native_project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.10"\n'
        'dependencies=["member[bundle]"]\n[tool.nab.workspace]\nmembers=["member"]\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl="{wheels.as_uri()}"\n',
        encoding="utf-8",
    )

    output = project / "uv.lock"
    args = (
        "lock",
        str(native_project),
        "--format",
        "uv",
        "--no-emit-workspace",
        "--output",
        str(output),
    )

    assert run(args) == 0
    assert run((*args, "--locked")) == 0
    assert run((*args, "--reproduce")) == 0

    uv.run("run", "python", "-I", _INSTALL_CHECKS, "without-member")


@pytest.mark.parametrize("import_packages", [False, True])
def test_uv_sync_reads_groups_of_a_projectless_workspace(
    uv: _Consumer, *, import_packages: bool
) -> None:
    root = uv.root
    native_project = root / "pyproject.toml"
    wheels = _publish_wheels(root)
    member = root / "member"
    member.mkdir()
    member_package = "false" if import_packages else "true"
    (member / "pyproject.toml").write_text(
        '[project]\nname="member"\nversion="1"\nrequires-python=">=3.10"\n'
        f'dependencies=["nativeleaf"]\n[tool.uv]\npackage={member_package}\n',
        encoding="utf-8",
    )
    import_setting = "import-uv-packages=true\n" if import_packages else ""
    manual = "" if import_packages else "[tool.nab.uv-packages]\nmember=false\n"
    native_project.write_text(
        '[dependency-groups]\ndocs=["nativeroot"]\n'
        '[tool.uv]\ndefault-groups=["docs"]\n'
        '[tool.uv.workspace]\nmembers=["member"]\n'
        '[tool.nab]\ndefault-groups=["docs"]\n'
        f"{import_setting}"
        '[tool.nab.workspace]\nmembers=["member"]\n'
        f"{manual}"
        f'[[tool.nab.indexes]]\nname="local"\nurl="{wheels.as_uri()}"\n',
        encoding="utf-8",
    )
    output = root / "uv.lock"
    args = (
        "lock",
        str(native_project),
        "--format",
        "uv",
        "--groups",
        "docs",
        "--project-requires-python",
        ">=3.10",
        "--output",
        str(output),
        "--no-cache",
        "--offline",
    )

    assert run(args) == 0
    assert run((*args, "--locked")) == 0

    selections = (
        (("--only-group", "docs"), {"nativeroot", "nativeleaf"}),
        (("--no-default-groups",), {"nativeleaf"}),
    )
    for selection, packages in selections:
        uv.run("sync", *selection)
        uv.check("exact", *sorted(packages))

    member_project = member / "pyproject.toml"
    text = member_project.read_text(encoding="utf-8")
    updated_package = "true" if import_packages else "false"
    member_project.write_text(
        text.replace(f"package={member_package}", f"package={updated_package}"),
        encoding="utf-8",
    )

    if import_packages:
        assert run((*args, "--locked")) == 1
        return

    assert run((*args, "--locked")) == 0

    text = native_project.read_text(encoding="utf-8")
    native_project.write_text(
        text.replace("member=false", "member=true"), encoding="utf-8"
    )

    assert run((*args, "--locked")) == 1


def test_uv_sync_reuses_a_root_needed_by_a_dependency(uv: _Consumer) -> None:
    root = uv.root
    native_project = root / "pyproject.toml"
    wheels = _publish_wheels(root)
    metadata = make_metadata("rootuser", "1", "app")
    publish_artifacts(
        wheels,
        "rootuser",
        {
            "rootuser-1-py3-none-any.whl": make_wheel_archive(
                "rootuser", "1", metadata, "py3-none-any"
            )
        },
    )
    native_project.write_text(
        '[project]\nname="app"\nversion="1"\nrequires-python=">=3.10"\n'
        'dependencies=["nativeleaf"]\n'
        '[dependency-groups]\ntools=["rootuser"]\n'
        "[tool.uv]\npackage=true\n"
        "[tool.nab.uv-packages]\napp=false\n"
        '[[tool.nab.local-sources]]\nname="app"\npath="."\neditable=true\n'
        f'[[tool.nab.indexes]]\nname="local"\nurl="{wheels.as_uri()}"\n',
        encoding="utf-8",
    )
    args = (
        "lock",
        str(native_project),
        "--format",
        "uv",
        "--groups",
        "tools",
        "--output",
        str(root / "uv.lock"),
        "--no-cache",
        "--offline",
    )

    assert run(args) == 0
    assert run((*args, "--locked")) == 0

    uv.run("sync", "--only-group", "tools")
    uv.check("exact", "rootuser", "nativeleaf")
