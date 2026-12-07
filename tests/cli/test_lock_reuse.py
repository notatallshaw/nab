from __future__ import annotations

import contextlib
import io
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import tomli

from nab._commands.lock import (
    _determine_lock_anchor,
    lock,
)
from nab._run import ConfigLadder, read_config_ladder
from nab.cli import run
from nab.config.discovery import SourceRoots
from nab_project.lockfile.disjointness import DisjointnessError
from nab_project.lockfile.errors import (
    MissingHashError,
)
from nab_project.lockfile.model import (
    IndexPin,
    SdistArtifact,
    TargetLock,
    WheelArtifact,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
    env_signature,
)
from nab_provider.targets.model import (
    ResolveTarget,
)

from .support import (
    V,
    lock_cli,
    make_pyproject,
    make_universal_pyproject,
    resolved_target_result,
    stub_resolve_result,
)


def _ladder(pyproject: Path) -> ConfigLadder:
    """Read the config ladder as ``nab lock`` does when no flag overrides a key."""
    return read_config_ladder(pyproject, {})


class TestDetermineLockAnchor:
    """``_determine_lock_anchor`` chooses between fresh and reused anchors."""

    _RECORDED = datetime(2024, 1, 1, tzinfo=timezone.utc)

    _ABSOLUTE = datetime(2026, 5, 1, tzinfo=timezone.utc)

    def _write_prior(self, target: Path) -> None:
        target.write_text(
            f"[tool.nab]\ncreated-at = {self._RECORDED.isoformat()}\n",
            encoding="utf-8",
        )

    def test_upgrade_returns_fresh(self, tmp_path: Path) -> None:
        # Even with a prior pylock present, --upgrade re-anchors.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=True
        )
        assert anchor != self._RECORDED
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_upgrade_notices_when_it_drops_a_cutoff(self, tmp_path: Path) -> None:
        # Re-anchoring over a reusable cutoff changes the resolve window, so
        # --upgrade names the cutoff it dropped instead of doing it silently.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _determine_lock_anchor(
                _ladder(pyproject), output=target, output_format="pylock", upgrade=True
            )
        notice = err.getvalue()
        assert "--upgrade re-anchored" in notice
        assert self._RECORDED.isoformat() in notice

    def test_upgrade_silent_on_fresh_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # With nothing to reuse, --upgrade has no window to drop, so no notice.
        monkeypatch.chdir(tmp_path)
        pyproject = make_pyproject(tmp_path)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _determine_lock_anchor(
                _ladder(pyproject), output=None, output_format="pylock", upgrade=True
            )
        assert err.getvalue() == ""

    def test_upgrade_silent_for_absolute_cutoff(self, tmp_path: Path) -> None:
        # An absolute uploaded-prior-to governs the resolve regardless of
        # --upgrade, so --upgrade does not drop it and prints no notice.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n',
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            anchor = _determine_lock_anchor(
                _ladder(pyproject), output=target, output_format="pylock", upgrade=True
            )
        assert err.getvalue() == ""
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_stdout_returns_fresh(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=Path("-"), output_format="pylock", upgrade=False
        )
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_non_pylock_returns_fresh(self, tmp_path: Path) -> None:
        # requirements format has no [tool.nab] block to read from.
        pyproject = make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject),
            output=tmp_path / "requirements.txt",
            output_format="requirements",
            upgrade=False,
        )
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_missing_lockfile_returns_fresh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        pyproject = make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=None, output_format="pylock", upgrade=False
        )
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_existing_lockfile_anchor_is_reused(self, tmp_path: Path) -> None:
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED

    def test_default_output_path_used_when_output_is_none(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # No --output but a pylock.toml in cwd -> reuse.
        monkeypatch.chdir(tmp_path)
        self._write_prior(tmp_path / "pylock.toml")
        pyproject = make_pyproject(tmp_path)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=None, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED

    def test_absolute_uploaded_prior_to_is_the_anchor(self, tmp_path: Path) -> None:
        # An absolute cutoff pins the anchor regardless of any prior lock.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n',
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._ABSOLUTE

    def test_absolute_cutoff_from_project_nab_toml_is_the_anchor(
        self, tmp_path: Path
    ) -> None:
        # An absolute cutoff set in the project-dir nab.toml (not pyproject)
        # must pin the anchor too: the resolve honours it, so the lock must.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(tmp_path)
        (tmp_path / "nab.toml").write_text(
            f'uploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n'
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._ABSOLUTE

    def test_invalid_config_falls_through_to_prior(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # uploaded-prior-to only belongs in project settings. The anchor
        # lookup falls back to the prior lock when the user config fails.
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(tmp_path)
        user_toml = tmp_path / "user.toml"
        user_toml.write_text(f'uploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n')

        def fake_roots(p: Path) -> SourceRoots:
            return SourceRoots(
                system_toml=None,
                user_toml=user_toml,
                project_dir=p.parent.resolve(),
                pyproject=p.resolve(),
            )

        monkeypatch.setattr("nab._run.config_search_roots", fake_roots)
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED

    def test_absolute_cutoff_ignored_under_upgrade(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{self._ABSOLUTE.isoformat()}"\n',
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=None, output_format="pylock", upgrade=True
        )
        assert anchor != self._ABSOLUTE
        assert (datetime.now(timezone.utc) - anchor).total_seconds() < 60

    def test_relative_cutoff_falls_through_to_prior(self, tmp_path: Path) -> None:
        target = tmp_path / "pylock.toml"
        self._write_prior(target)
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nuploaded-prior-to = "P4D"\n',
        )
        anchor = _determine_lock_anchor(
            _ladder(pyproject), output=target, output_format="pylock", upgrade=False
        )
        assert anchor == self._RECORDED


class TestLockAnchorReuse:
    """End-to-end: re-locking with an existing pylock reuses its anchor."""

    _RECORDED = datetime(2024, 1, 1, tzinfo=timezone.utc)

    def _relative_cutoff_relock(self, tmp_path: Path) -> tuple[Path, Path]:
        """A pylock recording ``_RECORDED`` and a project with a ``P4D`` cutoff."""
        prior = tmp_path / "pylock.toml"
        prior.write_text(
            f"[tool.nab]\ncreated-at = {self._RECORDED.isoformat()}\n",
        )
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[tool.nab]\nuploaded-prior-to = "P4D"\n',
        )
        return prior, pyproject

    def _relock_cutoff(self, tmp_path: Path, *, upgrade: bool = False) -> datetime:
        """The ``P4D`` window a re-lock over a recorded anchor resolves against."""
        prior, pyproject = self._relative_cutoff_relock(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ) as mock_resolve:
            lock(pyproject, output=prior, upgrade=upgrade)

        cutoff = mock_resolve.call_args.kwargs["inputs"].uploaded_prior_to
        assert isinstance(cutoff, datetime)
        return cutoff

    def test_relock_records_reused_anchor(self, tmp_path: Path) -> None:
        prior, pyproject = self._relative_cutoff_relock(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=prior)
        # New pylock's [tool.nab].created-at must equal the prior anchor.
        from nab_project.lockfile.builder import read_lockfile_anchor

        assert read_lockfile_anchor(prior) == self._RECORDED

    def test_upgrade_writes_fresh_anchor(self, tmp_path: Path) -> None:
        prior, pyproject = self._relative_cutoff_relock(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=prior, upgrade=True)
        from nab_project.lockfile.builder import read_lockfile_anchor

        new_anchor = read_lockfile_anchor(prior)
        assert new_anchor is not None
        assert new_anchor != self._RECORDED
        assert (datetime.now(timezone.utc) - new_anchor).total_seconds() < 60

    def test_absolute_cutoff_records_itself(self, tmp_path: Path) -> None:
        # An absolute uploaded-prior-to makes created-at deterministic.
        absolute = datetime(2026, 5, 1, tzinfo=timezone.utc)
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{absolute.isoformat()}"\n',
        )
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out)
        from nab_project.lockfile.builder import read_lockfile_anchor

        assert read_lockfile_anchor(out) == absolute

    def test_sub_minute_offset_cutoff_stays_readable(self, tmp_path: Path) -> None:
        # A cutoff offset carrying seconds is valid ISO 8601 but not valid TOML.
        absolute = datetime(
            2026, 5, 1, tzinfo=timezone(timedelta(minutes=19, seconds=32))
        )
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            f'[tool.nab]\nuploaded-prior-to = "{absolute.isoformat()}"\n',
        )
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out)
        from nab_project.lockfile.builder import read_lockfile_anchor

        assert tomli.loads(out.read_text())["tool"]["nab"]["created-at"] == absolute
        assert read_lockfile_anchor(out) == absolute

    def test_relative_cutoff_window_uses_reused_anchor(self, tmp_path: Path) -> None:
        # The reused created-at sets the resolve window and recorded provenance.
        assert self._relock_cutoff(tmp_path) == self._RECORDED - timedelta(days=4)

    def test_upgrade_moves_relative_cutoff_window(self, tmp_path: Path) -> None:
        fresh = self._relock_cutoff(tmp_path, upgrade=True)

        window = datetime.now(timezone.utc) - timedelta(days=4)
        assert abs((window - fresh).total_seconds()) < 60


def _hashed_pin(version: str, name: str, *, sha: str) -> IndexPin:
    """Like ``_foo_index_pin`` but with caller-chosen artifact hashes."""
    return IndexPin(
        name=name,
        version=version,
        index="pypi",
        sdist=SdistArtifact(
            filename=f"{name}-{version}.tar.gz",
            url=f"https://example.com/{name}-{version}.tar.gz",
            hashes=(("sha256", sha),),
        ),
        wheels=(
            WheelArtifact(
                filename=f"{name}-{version}-py3-none-any.whl",
                url=f"https://example.com/{name}-{version}-py3-none-any.whl",
                hashes=(("sha256", sha),),
            ),
        ),
    )


def _hashed_resolve_result(*, sha: str) -> ResolveResult:
    """A host resolve pinning foo 1.0 with caller-chosen artifact hashes."""
    target = ResolveTarget.for_host()
    return ResolveResult(
        targets=(target,),
        target_results=[
            TargetResult(
                target=target,
                success=True,
                pins={"foo": V("1.0")},
                lock=TargetLock(
                    target=target, pins={"foo": _hashed_pin("1.0", "foo", sha=sha)}
                ),
            )
        ],
    )


_CONFLICT_PROJECT = (
    '[project]\nname = "demo"\nversion = "0.1.0"\ndependencies = ["shared"]\n'
    "[project.optional-dependencies]\n"
    "cpu = []\n"
    "gpu = []\n"
    "[tool.nab]\n"
    'conflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n'
)


def _conflict_fork_result(*, shared: tuple[str, str]) -> ResolveResult:
    """Two conflict forks of the host environment, each pinning ``shared``.

    ``shared`` is a base dependency of both forks, so equal pins collapse to
    one entry and divergent pins are a refusal.
    """
    host = ResolveTarget.for_host()
    forks = tuple(
        host.with_selection((("extra", member),)) for member in ("cpu", "gpu")
    )

    return ResolveResult(
        targets=forks,
        target_results=[
            resolved_target_result(fork, {"shared": V(version)})
            for fork, version in zip(forks, shared, strict=True)
        ],
        env_base_names={env_signature(forks[0]): frozenset({"shared"})},
    )


class TestLockedFlag:
    """``nab lock --reproduce`` re-resolves and verifies the committed pylock."""

    def _write_lock(
        self,
        pyproject: Path,
        out: Path,
        result: ResolveResult,
        *extra_args: str,
    ) -> None:
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            lock_cli(str(pyproject), "--output", str(out), *extra_args)

    def _run_locked(
        self,
        pyproject: Path,
        out: Path,
        result: ResolveResult,
        *extra_args: str,
        status: int = 0,
    ) -> None:
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            lock_cli(
                str(pyproject),
                "--output",
                str(out),
                "--reproduce",
                *extra_args,
                status=status,
            )

    def test_unevaluable_root_marker_leaves_the_error_to_the_resolve(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The resolver reports an undecidable marker on a self-referencing extra."""
        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "probe"\nversion = "0.1.0"\ndependencies = []\n'
            "[project.optional-dependencies]\n"
            'fast = ["somepkg"]\n'
            "all = [\"probe[fast]; python_full_version ~= '3'\"]\n",
        )
        out = tmp_path / "pylock.toml"
        out.write_text(
            'lock-version = "1.0"\ncreated-by = "nab"\n'
            'extras = ["all"]\npackages = []\n'
        )
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=out, reproduce=True, offline=True, extras=("all",))

        err = capsys.readouterr().err
        assert 'cannot lock: marker python_full_version ~= "3"' in err
        assert "--reproduce" not in err
        assert "Traceback" not in err

    def test_up_to_date_exits_zero_without_writing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()
        self._run_locked(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        assert "is up to date" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_lock_offering_groups_is_up_to_date(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The name lands in ``default-groups`` while no run selects it.

        A checker comparing that array as it stands would call every lock
        that names the project's own dependencies out of date.
        """
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n[dependency-groups]\ndev = ["foo"]\n'
            '[tool.nab]\nbase-group = "default"\n',
        )
        out = tmp_path / "pylock.toml"
        result = stub_resolve_result(pins={"foo": V("1.0")})
        self._write_lock(pyproject, out, result, "--groups", "dev")
        capsys.readouterr()
        assert "default" in tomli.loads(out.read_text())["default-groups"]

        self._run_locked(pyproject, out, result, "--groups", "dev")
        assert "is up to date" in capsys.readouterr().err

    def test_a_renamed_base_group_is_out_of_date(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Renaming the base group makes the saved membership markers stale."""
        body = (
            '[project]\ndependencies = ["foo"]\n'
            '[dependency-groups]\ndev = ["foo"]\n'
            "[tool.nab]\n"
        )
        pyproject = make_pyproject(tmp_path, body + 'base-group = "default"\n')
        out = tmp_path / "pylock.toml"
        result = stub_resolve_result(pins={"foo": V("1.0")})
        self._write_lock(pyproject, out, result, "--groups", "dev")
        capsys.readouterr()
        assert tomli.loads(out.read_text())["default-groups"] == ["default"]

        pyproject.write_text(body + 'base-group = "base"\n', encoding="utf-8")
        self._run_locked(pyproject, out, result, "--groups", "dev", status=1)

        assert "out of date" in capsys.readouterr().err

    def test_out_of_date_version_exits_one_without_writing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()
        self._run_locked(
            pyproject,
            out,
            stub_resolve_result(pins={"foo": V("2.0")}),
            status=1,
        )

        assert "out of date" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_out_of_date_hash_change_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # Same version, different artifact hash: the compare looks past the
        # version, so a re-upload is still caught.
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        first = _hashed_resolve_result(sha="a" * 64)
        self._write_lock(pyproject, out, first)
        capsys.readouterr()
        changed = _hashed_resolve_result(sha="c" * 64)
        self._run_locked(pyproject, out, changed, status=1)

        assert "out of date" in capsys.readouterr().err

    def test_missing_lockfile_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._run_locked(pyproject, out, stub_resolve_result(), status=1)

        assert "no lockfile" in capsys.readouterr().err

    def test_unhashable_pin_during_render_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A pin that cannot be hashed makes the render fail; --reproduce reports
        # it and exits without touching the committed lock, like a normal lock.
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=stub_resolve_result(pins={"foo": V("1.0")}),
            ),
            patch(
                "nab._commands.lock.render_lock",
                side_effect=MissingHashError("no hash"),
            ),
        ):
            lock_cli(str(pyproject), "--output", str(out), "--reproduce", status=1)

        assert "cannot lock" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_divergent_base_dep_during_render_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # The forks agreed when the lock was committed and now pin the shared
        # base dependency differently.
        pyproject = make_pyproject(tmp_path, _CONFLICT_PROJECT)
        out = tmp_path / "pylock.toml"
        agreed = _conflict_fork_result(shared=("1.0", "1.0"))
        self._write_lock(pyproject, out, agreed, "--extras", "cpu", "gpu")
        capsys.readouterr()
        before = out.read_bytes()

        diverged = _conflict_fork_result(shared=("1.0", "2.0"))
        self._run_locked(pyproject, out, diverged, "--extras", "cpu", "gpu", status=1)

        err = capsys.readouterr().err
        assert "error: shared: the conflict forks of one environment pin" in err
        assert out.read_bytes() == before

    def test_disjointness_during_render_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        before = out.read_bytes()

        hint = "foo: 2 entries fire under env='py311-linux_x86_64'"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=stub_resolve_result(pins={"foo": V("1.0")}),
            ),
            patch(
                "nab._commands.lock.render_lock", side_effect=DisjointnessError(hint)
            ),
        ):
            lock_cli(str(pyproject), "--output", str(out), "--reproduce", status=1)

        assert f"error: {hint}\n" in capsys.readouterr().err
        assert out.read_bytes() == before

    def test_malformed_committed_lock_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A committed pylock that is not valid TOML exits with a message,
        # not a raw TOMLDecodeError.
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        out.write_text('lock-version = "1.0"\n<<<<<<< HEAD\n', encoding="utf-8")
        self._run_locked(
            pyproject,
            out,
            stub_resolve_result(pins={"foo": V("1.0")}),
            status=1,
        )

        assert "is not valid TOML" in capsys.readouterr().err

    def test_non_utf8_committed_lock_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A committed pylock that is not valid UTF-8 exits the same way,
        # not a raw UnicodeDecodeError.
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        self._write_lock(pyproject, out, stub_resolve_result(pins={"foo": V("1.0")}))
        capsys.readouterr()
        out.write_bytes(b"\xff\xfe not utf-8")
        self._run_locked(
            pyproject,
            out,
            stub_resolve_result(pins={"foo": V("1.0")}),
            status=1,
        )

        assert "is not valid TOML" in capsys.readouterr().err

    def test_requirements_format_unsupported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        lock_cli(
            str(pyproject),
            "--output",
            str(out),
            "--format",
            "requirements",
            "--reproduce",
            status=1,
        )

        assert "only supported for pylock" in capsys.readouterr().err
        assert not out.exists()

    def test_stdout_unsupported(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        lock_cli(str(pyproject), "--output", "-", "--reproduce", status=1)

        assert "only supported for pylock" in capsys.readouterr().err

    def test_universal_missing_lock(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        lock_cli(str(pyproject), "--output", str(out), "--reproduce", status=1)

        assert "no lockfile" in capsys.readouterr().err
        assert not out.exists()

    def test_local_source_paths_do_not_false_mismatch(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """A local-source path is relativized against the lock dir on both passes.

        The resolve is real, since a local source needs no index.  The lock
        goes in a subdirectory while the cwd stays at the project root, so a
        check pass relativizing against the cwd would render ``vendor`` where
        the committed lock holds ``../vendor`` and call a current lock stale.
        """
        vendor = tmp_path / "vendor"
        vendor.mkdir()
        (vendor / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0"\ndependencies = []\n'
        )

        pyproject = make_pyproject(
            tmp_path,
            '[project]\nname = "root"\nversion = "0"\ndependencies = ["foo"]\n'
            "[[tool.nab.local-sources]]\n"
            'name = "foo"\npath = "vendor"\n',
        )

        out = tmp_path / "sub" / "pylock.toml"
        out.parent.mkdir()
        monkeypatch.chdir(tmp_path)

        lock(pyproject, output=out, offline=True, cache=False)
        packages = tomli.loads(out.read_text())["packages"]
        assert [package["directory"]["path"] for package in packages] == ["../vendor"]

        capsys.readouterr()
        lock(pyproject, output=out, offline=True, cache=False, reproduce=True)
        assert "is up to date" in capsys.readouterr().err


class TestLockProvenanceCliOverrides:
    """A --project-* CLI override is recorded in the lockfile provenance."""

    def test_cli_override_recorded_in_pylock(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock_cli(
                str(pyproject), "--output", str(out), "--project-resolution", "lowest"
            )
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert block["cli-project-overrides"] == ["--project-resolution=lowest"]

    def test_no_cli_override_omits_key(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock_cli(str(pyproject), "--output", str(out))
        block = tomli.loads(out.read_text())["tool"]["nab"]
        assert "cli-project-overrides" not in block

    @pytest.mark.parametrize(
        "offline_flag", ["--offline", "--no-offline"], ids=["offline", "online"]
    )
    def test_command_line_records_replayable_arguments(
        self, tmp_path: Path, offline_flag: str
    ) -> None:
        pyproject = make_pyproject(tmp_path, "[project]\ndependencies = []\n")
        out = tmp_path / "pylock.toml"
        arguments = ("lock", str(pyproject), "--output", str(out), offline_flag)

        assert run(arguments) == 0

        recorded = tomli.loads(out.read_text())["tool"]["nab"]["command-line"]
        assert recorded == ["nab", *arguments]
        assert run(tuple(recorded[1:])) == 0
