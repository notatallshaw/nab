from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli
from packaging.version import Version

from nab import _run as nab_run
from nab._cli.definition.model import Scope
from nab._commands.download import download
from nab._commands.lock import lock
from nab.config.registry import OPTIONS
from nab_project.download import DownloadResult
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.builder import read_lockfile_anchor
from nab_project.lockfile.model import (
    IndexPin,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import ResolveResult, TargetResult
from nab_provider.provider import (
    BuildPolicy,
    DecisionOrder,
    DistPolicy,
    ResolutionStrategy,
)
from nab_provider.targets.model import ResolveTarget

from .support import run_cli, write_project_with_settings, write_toml

# The ``--project-*`` flags ``nab download`` is driven with, and the argv value
# each carries.  ``--project-mode`` needs a project declaring a matrix, so it
# gets its own tests and is named in the completeness check instead.
_DOWNLOAD_PROJECT_ARGV: tuple[tuple[str, str], ...] = (
    ("--project-resolution", "lowest"),
    ("--project-decision-order", "arrival"),
    ("--project-constraint", "b<2"),
    ("--project-constraint", "c<3"),
    ("--project-default-group", "dev"),
    ("--project-base-group", "main-deps"),
    ("--project-build-group", "build-reqs"),
    # >=3.10, not >=3.11: the host plans the targets now, so a floor above
    # the running interpreter fails the run before the assertions.
    ("--project-requires-python", ">=3.10"),
    ("--project-uploaded-prior-to", "2024-06-01T00:00:00Z"),
    ("--project-dist-policy", "sdist-only"),
    ("--project-metadata-policy", "prefer-wheel"),
    ("--project-assume-universal-deps", "True"),
    ("--project-assume-consistent-metadata", "True"),
    ("--project-cache-built-metadata", "True"),
    ("--project-allow-zip-sdists", "True"),
    ("--project-build-policy", "never"),
    ("--project-build-requires-depth", "3"),
)

# A ``[tool.nab]`` body declaring universal mode and the matrix it needs.
_UNIVERSAL_TOOL_NAB = (
    'mode = "universal"\n'
    "[tool.nab.matrix]\n"
    'python = "==3.11"\n'
    'platforms = ["linux_x86_64"]\n'
)


def _stub_resolve_result() -> ResolveResult:
    pin = IndexPin(
        name="foo",
        version="1.0",
        index="pypi",
        sdist=SdistArtifact(
            filename="foo-1.0.tar.gz",
            url="https://example.com/foo-1.0.tar.gz",
            hashes=(("sha256", "b" * 64),),
        ),
        wheels=(
            WheelArtifact(
                filename="foo-1.0-py3-none-any.whl",
                url="https://example.com/foo-1.0-py3-none-any.whl",
                hashes=(("sha256", "a" * 64),),
            ),
        ),
    )
    target = ResolveTarget.for_host()
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={"foo": Version("1.0")},
                lock=TargetLock(target=target, pins={"foo": pin}),
            )
        ],
    )


def test_lock_exits_cleanly_on_layered_config_error(
    hermetic_roots: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A category error from the lock ladder exits 1 without a traceback."""
    # A user nab.toml setting the PROJECT resolution key is a category
    # error the pyproject parser never sees, so it surfaces through the
    # lock ladder's SourceConfigError handler.
    write_project_with_settings(hermetic_roots)
    write_toml(tmp_path / "usr" / "nab.toml", 'resolution = "lowest"\n')
    with pytest.raises(SystemExit):
        lock(hermetic_roots / "pyproject.toml", output=hermetic_roots / "pylock.toml")
    assert "config error" in capsys.readouterr().err


def test_lock_exits_on_pyproject_user_key_via_fold(
    hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The parser fold: a USER key in pyproject [tool.nab] exits 1 with the
    registry category message, not the old unknown-key error."""
    write_project_with_settings(hermetic_roots, "offline = true\n")
    with pytest.raises(SystemExit):
        lock(hermetic_roots / "pyproject.toml", output=hermetic_roots / "pylock.toml")
    err = capsys.readouterr().err
    assert (
        "'offline' is a user-scope option and cannot be set in pyproject [tool.nab]"
        in err
    )
    assert "user-scope option" in err


class TestNoOpLock:
    """Explicit user defaults preserve the lock written with no user config."""

    def _lock_bytes(self, proj: Path, out: Path) -> bytes:
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            lock(proj, output=out, cache=False)
        # The config layer must not perturb the resolve knobs at defaults.
        kwargs = mock_resolve.call_args.kwargs
        assert kwargs["offline"] is False
        assert kwargs["resolution_strategy"] is None
        return out.read_bytes()

    def test_lock_output_byte_identical_at_defaults(
        self, tmp_path: Path, hermetic_roots: Path
    ) -> None:
        # Keep the cutoff and output argument stable in the recorded command.
        proj = write_project_with_settings(
            hermetic_roots, 'uploaded-prior-to = "2024-01-01T00:00:00Z"\n'
        )
        out = tmp_path / "pylock.toml"
        first = self._lock_bytes(proj, out)

        write_toml(
            tmp_path / "usr" / "nab.toml", 'format = "pylock"\noffline = false\n'
        )
        second = self._lock_bytes(proj, out)

        assert first == second
        (package,) = tomli.loads(first.decode("utf-8"))["packages"]
        assert (package["name"], package["version"]) == ("foo", "1.0")


class TestProjectCliOverrides:
    """``--project-*`` overrides flow through ``nab lock`` into the resolve."""

    def _lock_call(
        self, proj: Path, out: Path, extra: list[str]
    ) -> Mapping[str, object]:
        """The keywords this ``nab lock`` argv hands ``resolve_for_targets``."""
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.lock.write_lock"),
        ):
            run_cli("lock", str(proj), "--no-cache", "--output", str(out), *extra)
        return mock_resolve.call_args.kwargs

    def _lock_inputs(self, proj: Path, out: Path, extra: list[str]) -> ResolveInputs:
        """The settings that argv hands the resolve."""
        inputs = self._lock_call(proj, out, extra)["inputs"]
        assert isinstance(inputs, ResolveInputs)
        return inputs

    def test_project_dist_policy_reaches_resolve(self, hermetic_roots: Path) -> None:
        proj = write_project_with_settings(hermetic_roots)
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-dist-policy", "sdist-only"],
        )
        assert inputs.dist_policy is DistPolicy.SDIST_ONLY

    @pytest.mark.parametrize("enabled", [True, False])
    def test_project_assume_universal_deps_reaches_resolve(
        self, hermetic_roots: Path, enabled: bool
    ) -> None:
        proj = write_project_with_settings(
            hermetic_roots,
            f"assume-universal-deps = {str(not enabled).lower()}\n",
        )

        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-assume-universal-deps", str(enabled)],
        )

        assert inputs.assume_universal_deps is enabled

    @pytest.mark.parametrize(
        ("flag", "enabled"),
        [
            ("--project-allow-zip-sdists", True),
            ("--no-project-allow-zip-sdists", False),
        ],
    )
    def test_project_allow_zip_sdists_reaches_resolve(
        self, hermetic_roots: Path, flag: str, enabled: bool
    ) -> None:
        proj = write_project_with_settings(
            hermetic_roots, f"allow-zip-sdists = {str(not enabled).lower()}\n"
        )
        inputs = self._lock_inputs(proj, hermetic_roots / "pylock.toml", [flag])

        assert inputs.allow_zip_sdists is enabled
        assert inputs.build_policy is BuildPolicy.BUILD_LOCAL
        assert inputs.trust_unverified_sdist_deps is False

    @pytest.mark.parametrize(
        ("flag", "enabled"),
        [
            ("--project-cache-built-metadata", True),
            ("--no-project-cache-built-metadata", False),
        ],
    )
    def test_cache_built_metadata_flag_reaches_lock(
        self, hermetic_roots: Path, flag: str, enabled: bool
    ) -> None:
        proj = write_project_with_settings(
            hermetic_roots, f"cache-built-metadata = {str(not enabled).lower()}\n"
        )

        inputs = self._lock_inputs(proj, hermetic_roots / "pylock.toml", [flag])

        assert inputs.cache_built_metadata is enabled

    def test_project_dist_policy_override_replaces_trust(
        self, hermetic_roots: Path
    ) -> None:
        # The CLI dist-policy flag is a bare policy, so it replaces the whole
        # policy and resets the sdist-trust flag a lower layer set.
        proj = write_project_with_settings(
            hermetic_roots,
            'dist-policy = { policy = "wheel-or-sdist",'
            " trust-unverified-deps = true }\n",
        )
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-dist-policy", "sdist-only"],
        )
        assert inputs.dist_policy is DistPolicy.SDIST_ONLY
        assert inputs.trust_unverified_sdist_deps is False

    def test_project_build_requires_depth_reaches_resolve(
        self, hermetic_roots: Path
    ) -> None:
        # The file declares 1, so a resolve seeing 3 read it off the flag.
        proj = write_project_with_settings(hermetic_roots, "build-requires-depth = 1\n")
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-build-requires-depth", "3"],
        )
        assert inputs.build_requires_depth == 3

    def test_project_build_policy_reaches_resolve(self, hermetic_roots: Path) -> None:
        # The file declares build-remote, so a resolve seeing never read it
        # off the flag.
        proj = write_project_with_settings(
            hermetic_roots, 'build-policy = "build-remote"\n'
        )
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-build-policy", "never"],
        )
        assert inputs.build_policy is BuildPolicy.NEVER

    def test_project_mode_specific_takes_one_lock_from_a_matrix(
        self, hermetic_roots: Path
    ) -> None:
        # How a universal project takes one single-environment lock:
        # --project-mode outranks [tool.nab], so the declared matrix does
        # not apply and --python names the environment to resolve for.
        proj = write_project_with_settings(hermetic_roots, _UNIVERSAL_TOOL_NAB)
        call = self._lock_call(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-mode", "specific", "--python", "3.13"],
        )

        (target,) = call["targets"]
        assert target.python_version == "3.13"

    def test_project_mode_universal_needs_a_declared_matrix(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The other direction of the same flag: with no [tool.nab.matrix]
        # declared there are no targets, so universal mode is refused.
        proj = write_project_with_settings(hermetic_roots)
        out = hermetic_roots / "pylock.toml"

        run_cli(
            "lock",
            str(proj),
            "--no-cache",
            "--output",
            str(out),
            "--project-mode",
            "universal",
            status=1,
        )

        err = capsys.readouterr().err

        assert "--project-mode universal needs a matrix\n    try:" in err
        assert "pass --project-matrix-python and --project-matrix-platforms" in err
        assert "a top-level [matrix] table to the project's nab.toml" in err

    def test_project_decision_order_reaches_resolve(self, hermetic_roots: Path) -> None:
        # The file declares stable, so a resolve seeing arrival read the flag.
        proj = write_project_with_settings(
            hermetic_roots, 'decision-order = "stable"\n'
        )
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-decision-order", "arrival"],
        )
        assert inputs.decision_order is DecisionOrder.ARRIVAL

    def test_project_constraint_repeats_replace_the_file_list(
        self, hermetic_roots: Path
    ) -> None:
        # Repeats accumulate into the flag's own value, which then replaces
        # the declared list rather than extending it.
        proj = write_project_with_settings(hermetic_roots, 'constraints = ["a<1"]\n')
        inputs = self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-constraint", "b<2", "--project-constraint", "c<3"],
        )
        assert inputs.constraints == ("b<2", "c<3")

    def test_append_flag_does_not_swallow_positional_path(
        self, hermetic_roots: Path
    ) -> None:
        # An append flag on either side of the PATH must not consume it.
        proj = write_project_with_settings(hermetic_roots)
        out = hermetic_roots / "pylock.toml"
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.lock.write_lock"),
        ):
            run_cli(
                "lock",
                "--project-constraint",
                "a<1",
                str(proj),
                "--project-constraint",
                "b<2",
                "--no-cache",
                "--output",
                str(out),
            )
        call = mock_resolve.call_args
        assert call.args[0] == proj
        assert call.kwargs["inputs"].constraints == ("a<1", "b<2")

    def test_project_override_prints_reproducibility_notice(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        proj = write_project_with_settings(hermetic_roots)
        self._lock_inputs(
            proj,
            hermetic_roots / "pylock.toml",
            ["--project-dist-policy", "sdist-only"],
        )
        assert "--project-dist-policy -> sdist-only" in capsys.readouterr().err

    def test_absolute_uploaded_prior_to_override_keeps_anchor_in_sync(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # An absolute --project-uploaded-prior-to sets the resolve window and
        # becomes the lock anchor, so the written created-at matches the
        # cutoff the resolve used.
        proj = write_project_with_settings(hermetic_roots)
        out = hermetic_roots / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
        ) as mock_resolve:
            run_cli(
                "lock",
                str(proj),
                "--no-cache",
                "--output",
                str(out),
                "--project-uploaded-prior-to",
                "2024-06-01T00:00:00Z",
            )
        expected = datetime(2024, 6, 1, tzinfo=timezone.utc)
        assert mock_resolve.call_args.kwargs["inputs"].uploaded_prior_to == expected
        assert read_lockfile_anchor(out) == expected
        assert "--project-uploaded-prior-to -> 2024-06-01" in capsys.readouterr().err

    def test_lock_anchor_honors_absolute_cli_override(
        self, hermetic_roots: Path
    ) -> None:
        proj = write_project_with_settings(hermetic_roots)
        ladder = nab_run.read_config_ladder(
            proj, {"uploaded-prior-to": "2024-06-01T00:00:00Z"}
        )
        anchor = nab_run.lock_anchor(ladder)
        assert anchor == datetime(2024, 6, 1, tzinfo=timezone.utc)

    def test_relative_uploaded_prior_to_override_pins_no_anchor(
        self, hermetic_roots: Path
    ) -> None:
        # A P<n>D override sets the resolve window relative to the run but is
        # not a reusable absolute cutoff, so it pins no lock anchor.
        proj = write_project_with_settings(hermetic_roots)
        ladder = nab_run.read_config_ladder(proj, {"uploaded-prior-to": "P7D"})
        assert nab_run.lock_anchor(ladder) is None

    def test_lock_anchor_none_for_digit_run_past_int_limit(
        self, hermetic_roots: Path
    ) -> None:
        # A digit run past CPython's int limit raises a bare ValueError;
        # the ladder read holds it like any config error, so the anchor
        # read stays quiet.
        proj = write_project_with_settings(
            hermetic_roots, 'environment = { python = "3.' + "9" * 5000 + '" }\n'
        )
        assert nab_run.lock_anchor(nab_run.read_config_ladder(proj, {})) is None


class TestDownloadLadder:
    """``nab download`` shares ``nab lock``'s config ladder, not raw flags."""

    def _resolve_kwargs(
        self, proj: Path, out: Path, *, offline: bool | None = None
    ) -> Mapping[str, object]:
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.download.download_lock", return_value=download_result),
        ):
            download(proj / "pyproject.toml", output=out, cache=False, offline=offline)
        return mock_resolve.call_args.kwargs

    def test_project_toml_offline_honored(self, hermetic_roots: Path) -> None:
        # A project-dir nab.toml offline reaches the download resolve.
        write_project_with_settings(hermetic_roots)
        write_toml(hermetic_roots / "nab.toml", "offline = true\n")
        kwargs = self._resolve_kwargs(hermetic_roots, hermetic_roots / "out")
        assert kwargs["offline"] is True

    def test_env_offline_honored(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # NAB_OFFLINE reaches the download resolve.
        write_project_with_settings(hermetic_roots)
        monkeypatch.setenv("NAB_OFFLINE", "1")
        kwargs = self._resolve_kwargs(hermetic_roots, hermetic_roots / "out")
        assert kwargs["offline"] is True

    def test_project_toml_resolution_honored(self, hermetic_roots: Path) -> None:
        # A project-dir nab.toml resolution reaches the download resolve.
        write_project_with_settings(hermetic_roots, 'resolution = "lowest"\n')
        kwargs = self._resolve_kwargs(hermetic_roots, hermetic_roots / "out")
        assert kwargs["resolution_strategy"] is ResolutionStrategy.LOWEST

    def test_cli_offline_false_beats_env(
        self, hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # CLI is the highest rung: --offline False overrides NAB_OFFLINE=1.
        write_project_with_settings(hermetic_roots)
        monkeypatch.setenv("NAB_OFFLINE", "1")
        kwargs = self._resolve_kwargs(
            hermetic_roots, hermetic_roots / "out", offline=False
        )
        assert kwargs["offline"] is False

    def test_layered_config_error_exits(
        self, hermetic_roots: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A category error reached via the download ladder exits 1.
        write_project_with_settings(hermetic_roots)
        # The fixture's user_toml lives at <tmp>/usr; project_dir is <tmp>/proj.
        write_toml(
            hermetic_roots.parent / "usr" / "nab.toml", 'resolution = "lowest"\n'
        )
        with pytest.raises(SystemExit):
            download(hermetic_roots / "pyproject.toml", output=hermetic_roots / "out")
        assert "config error" in capsys.readouterr().err


class TestDownloadCliOverrides:
    """``nab download``'s own flags reach the config the resolve reads."""

    def _resolve_kwargs(self, proj: Path, extra: list[str]) -> Mapping[str, object]:
        """The kwargs a ``nab download`` argv hands ``resolve_for_targets``."""
        download_result = DownloadResult(written=(), skipped=())
        with (
            patch(
                "nab._resolve.resolve_for_targets", return_value=_stub_resolve_result()
            ) as mock_resolve,
            patch("nab._commands.download.download_lock", return_value=download_result),
        ):
            run_cli("download", str(proj), "--output", str(proj.parent / "out"), *extra)
        return mock_resolve.call_args.kwargs

    def _inputs(self, proj: Path, extra: list[str]) -> ResolveInputs:
        """The merged settings the resolve reads for this argv."""
        inputs = self._resolve_kwargs(proj, extra)["inputs"]
        assert isinstance(inputs, ResolveInputs)
        return inputs

    def test_project_overrides_reach_the_config(self, hermetic_roots: Path) -> None:
        # The file declares something other than each flag's value, so a value
        # the resolve sees came off the command line. ``default-groups`` stays
        # undeclared because its empty-tuple default already differs.
        proj = write_project_with_settings(
            hermetic_roots,
            'resolution = "highest"\n'
            'decision-order = "stable"\n'
            'constraints = ["a<1"]\n'
            'base-group = "file-base"\n'
            'build-group = "file-build"\n'
            'requires-python = ">=3.9"\n'
            "uploaded-prior-to = 2020-01-01T00:00:00Z\n"
            'dist-policy = "wheel-only"\n'
            'build-policy = "build-remote"\n'
            "build-requires-depth = 1\n",
        )

        kwargs = self._resolve_kwargs(
            proj, [arg for pair in _DOWNLOAD_PROJECT_ARGV for arg in pair]
        )
        inputs = kwargs["inputs"]

        assert isinstance(inputs, ResolveInputs)

        # --project-resolution keeps its own path into the resolver, so it is
        # the one flag here that does not land in the merged config.
        assert kwargs["resolution_strategy"] is ResolutionStrategy.LOWEST
        assert inputs.decision_order is DecisionOrder.ARRIVAL

        # Repeated --project-constraint accumulates, then replaces the list.
        assert inputs.constraints == ("b<2", "c<3")
        assert inputs.default_groups == ("dev",)
        assert inputs.base_group == "main-deps"
        assert inputs.build_group == "build-reqs"

        assert inputs.requires_python == ">=3.10"
        assert inputs.uploaded_prior_to == datetime(2024, 6, 1, tzinfo=timezone.utc)

        assert inputs.dist_policy is DistPolicy.SDIST_ONLY
        assert inputs.build_policy is BuildPolicy.NEVER
        assert inputs.allow_zip_sdists is True
        assert inputs.cache_built_metadata is True
        assert inputs.build_requires_depth == 3
        assert inputs.assume_universal_deps is True

    def test_no_allow_zip_sdists_replaces_project_true(
        self, hermetic_roots: Path
    ) -> None:
        proj = write_project_with_settings(hermetic_roots, "allow-zip-sdists = true\n")
        inputs = self._inputs(proj, ["--no-project-allow-zip-sdists"])

        assert inputs.allow_zip_sdists is False

    def test_every_project_flag_has_a_case(self) -> None:
        exercised = {flag for flag, _ in _DOWNLOAD_PROJECT_ARGV} | {"--project-mode"}
        assert exercised == {
            spec.cli_flag
            for spec in OPTIONS
            if spec.cli_flag is not None and spec.scope is Scope.PROJECT
        }

    def test_project_mode_specific_downloads_one_environment(
        self, hermetic_roots: Path
    ) -> None:
        # Same as the lock path: --project-mode specific shadows the declared
        # matrix, and --python names the environment to download for.
        proj = write_project_with_settings(hermetic_roots, _UNIVERSAL_TOOL_NAB)
        kwargs = self._resolve_kwargs(
            proj, ["--project-mode", "specific", "--python", "3.13"]
        )

        (target,) = kwargs["targets"]
        assert target.python_version == "3.13"

    def test_a_cli_matrix_reaches_the_download_resolve(
        self, hermetic_roots: Path
    ) -> None:
        """The matrix flags reach ``download``'s override call, not just lock's."""
        proj = write_project_with_settings(hermetic_roots)

        kwargs = self._resolve_kwargs(
            proj,
            [
                "--project-mode",
                "universal",
                "--project-matrix-python",
                "==3.11",
                "--project-matrix-platforms",
                "linux_x86_64",
                "macos_arm64",
            ],
        )

        assert [target.platform_id for target in kwargs["targets"]] == [
            "linux_x86_64",
            "macos_arm64",
        ]

    def test_cache_dir_flag_reaches_the_resolve(self, hermetic_roots: Path) -> None:
        proj = write_project_with_settings(hermetic_roots)
        cache_dir = hermetic_roots / "wheels-cache"
        kwargs = self._resolve_kwargs(proj, ["--cache-dir", str(cache_dir)])
        assert kwargs["cache_dir"] == cache_dir

    def test_no_cache_drops_the_cache_dir(self, hermetic_roots: Path) -> None:
        # --no-cache wins over a --cache-dir on the same command line.
        proj = write_project_with_settings(hermetic_roots)
        kwargs = self._resolve_kwargs(
            proj, ["--no-cache", "--cache-dir", str(hermetic_roots / "wheels-cache")]
        )
        assert kwargs["cache_dir"] is None

    def test_no_workspace_discovery_leaves_members_undiscovered(
        self, hermetic_roots: Path
    ) -> None:
        proj = write_project_with_settings(
            hermetic_roots, '[tool.nab.workspace]\nmembers = ["alpha"]\n'
        )
        write_toml(
            hermetic_roots / "alpha" / "pyproject.toml",
            '[project]\nname = "alpha"\nversion = "0"\ndependencies = []\n',
        )
        assert [s.name for s in self._inputs(proj, []).local_sources] == ["alpha"]

        assert self._inputs(proj, ["--no-workspace-discovery"]).local_sources == ()
