"""Exercise CI selection against the real nox install closures and Git diffs."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from tasks.ci import select_tests

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKSPACES = select_tests.workspace_inputs(REPO_ROOT / "noxfile.py")
GIT = shutil.which("git")
assert GIT is not None


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("nab-resolver/src/nab_resolver/ranges.py", list(WORKSPACES)),
        ("nab-resolver/tests/property/test_pubgrub_resolver.py", ["resolver"]),
        (
            "nab-markersets/src/nab_markersets/_markersets.py",
            ["provider", "project", "umbrella"],
        ),
        (
            "nab-provider/src/nab_provider/ranges.py",
            ["provider", "project", "umbrella"],
        ),
        (
            "nab-candidates/src/nab_candidates/resolution.py",
            ["candidates", "provider", "project", "umbrella"],
        ),
        ("nab-candidates/tests/test_preference_core.py", ["candidates"]),
        (
            "nab-index/src/nab_index/simple/client.py",
            ["provider", "project", "umbrella"],
        ),
        (
            "nab-project/tests/property_python/test_alignment.py",
            ["project"],
        ),
        ("src/nab/cli.py", ["project", "umbrella"]),
        ("tests/test_output.py", ["umbrella"]),
        ("docs/reference/cli.md", ["project", "umbrella"]),
        ("README.md", ["umbrella"]),
        ("conftest.py", list(WORKSPACES)),
        (
            "nab-project/test-support/nab_test_support/tests/conftest.py",
            list(WORKSPACES),
        ),
        ("pyproject.toml", list(WORKSPACES)),
        ("noxfile.py", list(WORKSPACES)),
        ("pylock.dev.toml", list(WORKSPACES)),
        (".github/workflows/test.yml", list(WORKSPACES)),
        ("tasks/ci/select_tests.py", list(WORKSPACES)),
        ("new-package/src/new_package/__init__.py", list(WORKSPACES)),
        ("nab-resolver-other/file.py", list(WORKSPACES)),
    ],
)
def test_changed_path_selects_its_consumers(path: str, expected: list[str]) -> None:
    assert select_tests.select_workspaces([path], WORKSPACES) == expected


def test_code_changes_run_one_python_per_job_on_all_platforms() -> None:
    paths = ["nab-index/src/nab_index/simple/client.py"]
    outputs = select_tests.job_outputs(["project", "umbrella"], WORKSPACES, paths)
    cells = json.loads(outputs["test-matrix"])["include"]

    for os_name in ("macos", "windows"):
        assert [row for row in cells if row["os"] == os_name] == [
            {"os": os_name, "python": "3.10"},
            {"os": os_name, "python": "3.15"},
            {"os": os_name, "python": "3.15t"},
        ]

    linux = {row["python"] for row in cells if row["os"] == "ubuntu"}
    assert linux == {*select_tests.PYTHON_VERSIONS, "3.15t", "3.10.4"}
    assert json.loads(outputs["benchmark-matrix"])["include"] == [
        {"os": "ubuntu", "python": "3.15", "reports": True}
    ]


@pytest.mark.parametrize(
    ("path", "workspaces"),
    [
        ("docs/index.md", ["project", "umbrella"]),
        ("benchmarks/project/scenarios/universal.toml", ["project", "umbrella"]),
        ("benchmarks/resolver/range_scenarios.py", list(WORKSPACES)),
    ],
)
def test_docs_and_benchmark_inputs_use_one_ordinary_linux_job(
    path: str, workspaces: list[str]
) -> None:
    selected = select_tests.select_workspaces([path], WORKSPACES)
    assert selected == workspaces
    outputs = select_tests.job_outputs(selected, WORKSPACES, [path])
    assert json.loads(outputs["test-matrix"])["include"] == [
        {"os": "ubuntu", "python": "3.15"}
    ]
    skips = json.loads(outputs["allowed-skips"])
    assert {"property-tests", "crosshair-tests"}.issubset(skips)
    assert ("benchmarks" in skips) == path.startswith("docs/")
    if outputs["benchmarks"] == "true":
        assert {"os": "windows", "python": "3.15"} in json.loads(
            outputs["benchmark-matrix"]
        )["include"]


def test_full_linux_compatibility_runs_when_there_is_no_pr_diff() -> None:
    outputs = select_tests.job_outputs(list(WORKSPACES), WORKSPACES, None)
    linux = {
        row["python"]
        for row in json.loads(outputs["test-matrix"])["include"]
        if row["os"] == "ubuntu"
    }
    assert {"3.14t", "3.11.0", "3.12.0", "3.13.0", "3.14.0"} <= linux
    assert json.loads(outputs["allowed-skips"]) == []


@pytest.mark.parametrize(
    ("path", "required"),
    [
        ("nab-provider/src/nab_provider/targets/tags.py", True),
        ("nab-provider/tests/targets/test_target.py", True),
        ("src/nab/config/values/targets.py", True),
        ("tasks/ci/check_target.py", True),
        (".github/workflows/test.yml", True),
        ("nab-provider/src/nab_provider/targets/README.md", False),
        ("nab-provider/src/nab_provider/provider.py", False),
    ],
)
def test_target_checks_are_required_only_when_selected(
    path: str, *, required: bool
) -> None:
    outputs = select_tests.job_outputs(list(WORKSPACES), WORKSPACES, [path])

    assert outputs["targets"] == str(required).lower()
    assert ("packaging-wheel" in outputs) is required
    for job in ("targets", "linux-targets", "android-target"):
        assert (job in json.loads(outputs["allowed-skips"])) != required


def test_reference_wheel_tracks_the_locked_artifact(tmp_path: Path) -> None:
    lock = tmp_path / "pylock.toml"
    lock.write_text(
        '[[packages]]\nname = "other"\n[[packages]]\nname = "packaging"\n'
        '[[packages.wheels]]\nurl = "https://example.org/packaging-1-py3-none-any.whl"\n'
        'hashes.sha256 = "abcd"\n',
        encoding="utf-8",
    )

    assert select_tests.packaging_wheel(lock) == (
        "https://example.org/packaging-1-py3-none-any.whl#sha256=abcd"
    )


def test_combined_changes_and_empty_comparison() -> None:
    assert select_tests.select_workspaces(
        ["src/nab/cli.py", "nab-index/tests/test_client.py"], WORKSPACES
    ) == ["project", "umbrella"]
    assert select_tests.select_workspaces([], WORKSPACES) == list(WORKSPACES)
    assert select_tests.select_workspaces(
        ["src/nab/cli.py", "conftest.py"], WORKSPACES
    ) == list(WORKSPACES)


def test_install_closure_changes_affect_selection() -> None:
    workspaces = {
        **WORKSPACES,
        "host": (["nab-resolver", "nab-index"], ["host/tests"], []),
    }
    assert select_tests.select_workspaces(
        ["nab-index/src/nab_index/simple/client.py"], workspaces
    ) == ["provider", "project", "umbrella", "host"]


def test_selected_pytest_paths_keep_downstream_properties() -> None:
    outputs = select_tests.selection_outputs(["project", "umbrella"], WORKSPACES)
    assert outputs == {
        "workspaces": "project umbrella",
        "test-paths": "nab-provider/tests nab-project/tests nab-index/tests tests",
        "resolver": "false",
    }
    outputs = select_tests.selection_outputs(list(WORKSPACES), WORKSPACES)
    assert outputs["resolver"] == "true"
    assert outputs["test-paths"].split().count("nab-provider/tests") == 1
    assert "nab-resolver/tests" in outputs["test-paths"].split()


def test_crosshair_is_owned_by_the_resolver() -> None:
    """Keep the conditional CrossHair job aligned with the marked tests it runs."""
    marked = []
    test_paths = {path for _, paths, _ in WORKSPACES.values() for path in paths}
    for path in sorted(
        path
        for directory in test_paths
        for path in (REPO_ROOT / directory).rglob("test_*.py")
    ):
        source = path.read_text(encoding="utf-8")
        if "crosshair" not in source:
            continue
        if any(
            isinstance(node, ast.Attribute)
            and node.attr == "crosshair"
            and isinstance(node.value, ast.Attribute)
            and node.value.attr == "mark"
            for node in ast.walk(ast.parse(source))
        ):
            marked.append(path.relative_to(REPO_ROOT))
    assert marked
    assert all(path.is_relative_to("nab-resolver/tests") for path in marked)


def _git(root: Path, *args: str) -> str:
    """Run Git in a disposable repository, returning its stripped output."""
    assert GIT is not None
    return subprocess.check_output(  # noqa: S603 - fixed test commands in a disposable repository
        [GIT, *args], cwd=root, text=True
    ).strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-b", "main")
    _git(tmp_path, "config", "user.name", "Test")
    _git(tmp_path, "config", "user.email", "test@example.org")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "nab-resolver").mkdir()
    (tmp_path / "nab-resolver" / "old.py").write_text("original\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "Initial")
    return tmp_path


@pytest.mark.parametrize("rename", [False, True])
def test_git_diff_keeps_deleted_resolver_paths(
    repository: Path, *, rename: bool
) -> None:
    _git(repository, "checkout", "-b", "topic")
    original = repository / "nab-resolver" / "old.py"
    if rename:
        (repository / "src").mkdir()
        original.rename(repository / "src" / "new.py")
    else:
        original.unlink()
    _git(repository, "add", "-A")
    _git(repository, "commit", "-m", "Change paths")
    paths = select_tests.changed_paths(repository, "main", "HEAD")
    assert "nab-resolver/old.py" in paths
    assert select_tests.select_workspaces(paths, WORKSPACES) == list(WORKSPACES)
    if rename:
        assert "src/new.py" in paths


def test_git_diff_uses_merge_base(repository: Path) -> None:
    _git(repository, "checkout", "-b", "topic")
    (repository / "src").mkdir()
    (repository / "src" / "cli.py").write_text("topic\n", encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Add CLI")
    _git(repository, "checkout", "main")
    (repository / "nab-resolver" / "old.py").write_text(
        "main changed\n", encoding="utf-8"
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Change resolver")
    assert select_tests.changed_paths(repository, "main", "topic") == ["src/cli.py"]


@pytest.mark.parametrize("base", [None, "missing-ref"])
def test_main_and_failed_comparisons_run_everything(
    tmp_path: Path, base: str | None
) -> None:
    output = tmp_path / "output"
    args = ["--output", str(output)]
    if base is not None:
        args.extend(["--base", base])
    select_tests.main(args)
    assert output.read_text(encoding="utf-8").splitlines() == [
        f"{key}={value}"
        for key, value in select_tests.job_outputs(
            list(WORKSPACES), WORKSPACES, None
        ).items()
    ]


def test_missing_workspace_definition_fails(tmp_path: Path) -> None:
    noxfile = tmp_path / "noxfile.py"
    noxfile.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="defines no WORKSPACES"):
        select_tests.workspace_inputs(noxfile)


def test_pr_comparison_writes_selected_arguments(repository: Path) -> None:
    (repository / "noxfile.py").write_text(
        f"WORKSPACES = {WORKSPACES!r}\n", encoding="utf-8"
    )
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Add workspace configuration")
    _git(repository, "checkout", "-b", "topic")
    (repository / "nab-index").mkdir()
    (repository / "nab-index" / "client.py").write_text("changed\n", encoding="utf-8")
    _git(repository, "add", ".")
    _git(repository, "commit", "-m", "Change index")
    output = repository / "output"
    select_tests.main(["--base", "main", "--output", str(output)], root=repository)
    lines = output.read_text(encoding="utf-8").splitlines()
    matrices = dict(line.split("=", 1) for line in lines if "-matrix=" in line)
    assert set(matrices) == {"test-matrix", "benchmark-matrix"}
    assert all(json.loads(value)["include"] for value in matrices.values())
    assert [line for line in lines if "-matrix=" not in line] == [
        "workspaces=provider project umbrella",
        "test-paths=nab-markersets/tests nab-provider/tests nab-project/tests nab-index/tests tests",
        "resolver=false",
        "benchmarks=true",
        "dists=true",
        "standalone=false",
        "properties=true",
        "targets=false",
        (
            'allowed-skips=["crosshair-tests", "targets", "linux-targets", '
            '"android-target", "standalone"]'
        ),
    ]


@pytest.mark.parametrize(
    ("paths", "expected"),
    [
        (None, {"benchmarks", "dists", "standalone"}),
        ([], {"benchmarks", "dists", "standalone"}),
        (["docs/index.md"], set()),
        (["nab-index/src/nab_index/simple/client.py"], {"benchmarks", "dists"}),
        (["nab-candidates/tests/test_solver_only.py"], {"dists"}),
        (["nab-index/tests/http_backend_install_checks.py"], {"dists"}),
        (["nab-index/tests/test_standalone.py"], {"dists"}),
        (["nab-provider/tests/test_provider_imports.py"], {"dists"}),
        (["nab-resolver/tests/test_import_footprint.py"], {"dists"}),
        (["nab-markersets/tests/test_sets.py"], {"standalone"}),
        (["benchmarks/project/scenarios.py"], {"benchmarks"}),
        (
            ["nab-project/test-support/nab_test_support/tests/conftest.py"],
            {"benchmarks", "dists", "standalone"},
        ),
        (["tasks/build_dists.py"], {"dists"}),
        (["tasks/check_installed.py"], {"dists"}),
        (["docs/index.md", "pyproject.toml"], {"benchmarks", "dists", "standalone"}),
        (
            ["docs/index.md", "new-package/file.py"],
            {"benchmarks", "dists", "standalone"},
        ),
        (["nab-markersets-other/file.py"], {"benchmarks", "dists", "standalone"}),
    ],
)
def test_auxiliary_jobs_and_allowed_skips(
    paths: list[str] | None, expected: set[str]
) -> None:
    selected = select_tests.select_workspaces(paths or [], WORKSPACES)
    outputs = select_tests.job_outputs(selected, WORKSPACES, paths)
    assert {
        job for job in ("benchmarks", "dists", "standalone") if outputs[job] == "true"
    } == expected
    skipped = set(json.loads(outputs["allowed-skips"]))
    assert (
        skipped & {"benchmarks", "dists", "standalone"}
        == {"benchmarks", "dists", "standalone"} - expected
    )
    assert ("crosshair-tests" in skipped) == (outputs["resolver"] == "false")


@pytest.mark.parametrize(
    "value",
    [
        "[]",
        "{}",
        "{1: ([], [], [])}",
        "{'resolver': ([], [])}",
        "{'resolver': ((), [], [])}",
        "{'resolver': ([1], [], [])}",
    ],
)
def test_invalid_workspace_table_fails(tmp_path: Path, value: str) -> None:
    noxfile = tmp_path / "noxfile.py"
    noxfile.write_text(f"WORKSPACES = {value}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="WORKSPACES|workspace"):
        select_tests.workspace_inputs(noxfile)
