from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from packaging.version import Version

from nab._commands.lock import (
    _emit,
    _emit_or_exit,
    _emit_pylock,
    lock,
)
from nab_index.atomic import atomic_write_text
from nab_project.lockfile.model import (
    ArchivePin,
    LocalPin,
    LockInput,
    PinShape,
    TargetLock,
)
from nab_project.resolve import (
    ResolveResult,
    TargetResult,
)
from nab_provider.targets.model import (
    ResolveTarget,
)

from .support import (
    V,
    foo_index_pin,
    make_index_pins,
    make_pyproject,
    make_target,
    make_target_lock,
    make_universal_pyproject,
    multi_tuple_universal_result,
    resolved_target_result,
    sidecarless_wheel,
    stub_resolve_result,
    universal_result,
)


def _lock_input(pins: dict[str, PinShape]) -> LockInput:
    """The lock input one host-target resolve of ``pins`` produces."""
    target = ResolveTarget.for_host()
    return LockInput(targets={target.label: TargetLock(target=target, pins=pins)})


def _stub_lock_input(pins: dict[str, Version] | None = None) -> LockInput:
    """``_lock_input`` over index pins, for the emit helpers."""
    return _lock_input(make_index_pins(pins if pins is not None else {"foo": V("1.0")}))


def _workspace_pyproject(tmp_path: Path, *, universal: bool = False) -> Path:
    """Build a workspace root with one member named ``alpha``."""
    member_dir = tmp_path / "alpha"
    member_dir.mkdir()
    (member_dir / "pyproject.toml").write_text(
        '[project]\nname = "alpha"\nversion = "0"\n'
    )
    body = '[project]\nname = "ws"\nversion = "0"\ndependencies = ["foo"]\n'
    if universal:
        body += (
            "[tool.nab]\n"
            'mode = "universal"\n'
            "[tool.nab.matrix]\n"
            'python = "==3.11"\n'
            'platforms = ["linux_x86_64"]\n'
        )
    body += '[tool.nab.workspace]\nmembers = ["alpha"]\n'
    return make_pyproject(tmp_path, body)


class TestNoEmitWorkspace:
    """``--no-emit-workspace`` drops workspace pins from the lockfile."""

    @staticmethod
    def _alpha_and_foo_result() -> ResolveResult:
        """A single-environment result with a workspace pin (alpha) and foo."""
        return stub_resolve_result(pins={"alpha": V("0"), "foo": V("1.0")})

    @staticmethod
    def _alpha_and_foo_universal() -> ResolveResult:
        """A universal result with alpha + foo on a single tuple."""
        tup = make_target()
        return ResolveResult(
            targets=(tup,),
            target_results=[
                resolved_target_result(tup, {"alpha": V("0"), "foo": V("1.0")})
            ],
        )

    def test_specific_pylock_drops_workspace_pin(self, tmp_path: Path) -> None:
        """Specific mode + pylock with the flag set drops the workspace pin."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "foo"' in text
        assert 'name = "alpha"' not in text

    def test_specific_pylock_flag_off_keeps_workspace_pin(self, tmp_path: Path) -> None:
        """Without the flag, workspace pins remain in the lockfile."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out)
        text = out.read_text()
        assert 'name = "alpha"' in text

    def test_specific_count_message_reflects_filter(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The ``Wrote ... (N packages)`` count drops by the filtered amount."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        assert "(1 package)" in capsys.readouterr().err

    def test_specific_requirements_drops_workspace_pin(self, tmp_path: Path) -> None:
        """Requirements format also honours --no-emit-workspace."""
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, format="requirements", no_emit_workspace=True)
        text = out.read_text()
        assert "foo==1.0" in text
        assert "alpha==" not in text

    def test_universal_pylock_drops_workspace_pin(self, tmp_path: Path) -> None:
        """Universal pylock drops workspace pins from the merged output."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "foo"' in text
        assert 'name = "alpha"' not in text

    def test_universal_requirements_stdout_drops_workspace_pin(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Universal requirements + stdout drops workspace pin lines."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(
                pyproject,
                output=Path("-"),
                format="requirements-without-hashes",
                no_emit_workspace=True,
            )
        out = capsys.readouterr().out
        assert "foo==1.0" in out
        assert "alpha==" not in out

    def test_universal_requirements_template_drops_workspace_pin(
        self, tmp_path: Path
    ) -> None:
        """Universal requirements + templated --output drops workspace pins."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        out = tmp_path / "constraints-{python_version}.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(
                pyproject,
                output=out,
                format="requirements-without-hashes",
                no_emit_workspace=True,
            )
        text = (tmp_path / "constraints-3.11.txt").read_text()
        assert "foo==1.0" in text
        assert "alpha==" not in text

    def test_universal_requirements_single_tuple_file_drops_workspace_pin(
        self, tmp_path: Path
    ) -> None:
        """Single-tuple universal + plain --output path filters workspace pins."""
        pyproject = _workspace_pyproject(tmp_path, universal=True)
        out = tmp_path / "requirements.txt"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_universal(),
        ):
            lock(
                pyproject,
                output=out,
                format="requirements-without-hashes",
                no_emit_workspace=True,
            )
        text = out.read_text()
        assert "foo==1.0" in text
        assert "alpha==" not in text

    def test_flag_without_workspace_is_a_noop(self, tmp_path: Path) -> None:
        """No workspace declared: --no-emit-workspace leaves pins intact."""
        # _make_pyproject builds a plain project with no [tool.nab.workspace].
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=self._alpha_and_foo_result(),
        ):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "alpha"' in text
        assert 'name = "foo"' in text

    def test_specific_pylock_drops_dependency_edge_to_workspace(
        self, tmp_path: Path
    ) -> None:
        """A retained package keeps no forward edge to the dropped member."""
        target = ResolveTarget.for_host()
        pins = {"alpha": V("0"), "foo": V("1.0")}
        result = ResolveResult(
            targets=(target,),
            target_results=[
                TargetResult(
                    target=target,
                    success=True,
                    pins=pins,
                    lock=make_target_lock(target, pins, {"foo": ("alpha",)}),
                )
            ],
        )
        pyproject = _workspace_pyproject(tmp_path)
        out = tmp_path / "pylock.toml"
        with patch("nab._resolve.resolve_for_targets", return_value=result):
            lock(pyproject, output=out, no_emit_workspace=True)
        text = out.read_text()
        assert 'name = "foo"' in text
        # alpha's [[packages]] row and the dangling forward edge are both gone.
        assert 'name = "alpha"' not in text


class TestRelockDiffSummary:
    """``_emit`` reports what changed against the prior pylock."""

    def test_first_lock_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "pylock.toml"
        _emit(_stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out)
        err = capsys.readouterr().err
        assert err.strip().endswith("(1 package)")

    def test_relock_reports_added_upgraded_removed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Each kind gets a distinct count, so a swapped label changes the line."""
        out = tmp_path / "pylock.toml"
        prior = {
            "upgraded": V("1.0"),
            "removed1": V("1.0"),
            "removed2": V("1.0"),
            "removed3": V("1.0"),
        }
        _emit(_stub_lock_input(prior), output_format="pylock", output=out)
        capsys.readouterr()

        _emit(
            _stub_lock_input(
                {"upgraded": V("2.0"), "added1": V("1.0"), "added2": V("1.0")}
            ),
            output_format="pylock",
            output=out,
        )

        err = capsys.readouterr().err.strip()
        assert err.endswith("(3 packages: 2 added, 1 upgraded, 3 removed)")

    def test_relock_reports_downgrade(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "pylock.toml"
        _emit(_stub_lock_input({"foo": V("2.0")}), output_format="pylock", output=out)
        capsys.readouterr()
        _emit(_stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(1 package: 1 downgraded)")

    def test_relock_unchanged_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A re-lock with identical pins prints no diff suffix."""
        out = tmp_path / "pylock.toml"
        for _ in range(2):
            _emit(
                _stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out
            )
        assert capsys.readouterr().err.strip().endswith("(1 package)")

    def test_relock_unchanged_with_local_pin_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A local pin has no recorded version, so an unchanged relock
        must not count it as added."""
        out = tmp_path / "pylock.toml"
        src = tmp_path / "alpha"
        src.mkdir()
        lock_input = _lock_input(
            {
                "foo": foo_index_pin("1.0", "foo"),
                "alpha": LocalPin(name="alpha", version="0", path=str(src)),
            }
        )
        for _ in range(2):
            _emit(lock_input, output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(2 packages)")

    def test_relock_unchanged_with_archive_pin_prints_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An archive pin records a version, so an unchanged relock must
        diff it (not count it as removed)."""
        out = tmp_path / "pylock.toml"
        lock_input = _lock_input(
            {
                "foo": ArchivePin(
                    name="foo",
                    version="1.0",
                    url="https://ex.com/foo-1.0.tar.gz",
                    hashes=(("sha256", "e" * 64),),
                ),
            }
        )
        for _ in range(2):
            _emit(lock_input, output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(1 package)")

    def test_unparseable_prior_falls_back_to_plain_line(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        out = tmp_path / "pylock.toml"
        out.write_text("this is not valid toml === {[\n")
        _emit(_stub_lock_input({"foo": V("1.0")}), output_format="pylock", output=out)
        assert capsys.readouterr().err.strip().endswith("(1 package)")

    def test_stdout_emits_no_diff(self, capsys: pytest.CaptureFixture[str]) -> None:
        _emit(
            _stub_lock_input({"foo": V("1.0")}),
            output_format="pylock",
            output=Path("-"),
        )
        captured = capsys.readouterr()
        assert "added" not in captured.err
        assert "packages" not in captured.err

    def test_requirements_format_emits_no_diff(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A requirements re-lock keeps the plain line; only pylock diffs."""
        out = tmp_path / "requirements.txt"
        for _ in range(2):
            _emit(
                _stub_lock_input({"foo": V("1.0")}),
                output_format="requirements",
                output=out,
            )
        assert capsys.readouterr().err.strip().endswith("(1 package)")


class TestPylockOutputNameValidation:
    """``--output`` is validated against the PEP 751 file-name rule."""

    def test_specific_rejects_hyphen_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "pylock-dev.toml")
        err = capsys.readouterr().err
        assert "PEP 751" in err
        assert "pylock.dev.toml" in err

    def test_universal_rejects_hyphen_name(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_universal_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=universal_result(success=True),
            ),
            pytest.raises(SystemExit, match="1"),
        ):
            lock(pyproject, output=tmp_path / "pylock-dev.toml")
        assert "PEP 751" in capsys.readouterr().err

    def test_specific_accepts_named_pylock(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "pylock.dev.toml"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out)
        assert out.exists()

    def test_unparseable_name_suggests_pylock_toml(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A name with no recoverable label suggests the bare ``pylock.toml``."""
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / "lock.toml")
        assert "pylock.toml" in capsys.readouterr().err

    @pytest.mark.parametrize("raw", [".", "/", ""])
    def test_empty_name_rejected_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], raw: str
    ) -> None:
        """A directory-like ``--output`` has no file name, so it exits 1."""
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=Path(raw))
        err = capsys.readouterr().err
        assert "names a directory, not a file" in err
        assert "pylock.toml" in err

    @pytest.mark.parametrize("raw", ["sub/-", "a/b/-"])
    def test_hyphen_name_rejected_cleanly(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], raw: str
    ) -> None:
        """A non-stdout ``-`` component whose dotted form is invalid still exits 1."""
        pyproject = make_pyproject(tmp_path)
        with pytest.raises(SystemExit, match="1"):
            lock(pyproject, output=tmp_path / raw)
        err = capsys.readouterr().err
        assert "PEP 751" in err
        assert "pylock.toml" in err

    def test_stdout_skips_validation(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=Path("-"))
        assert 'lock-version = "1.0"' in capsys.readouterr().out

    def test_requirements_format_skips_validation(self, tmp_path: Path) -> None:
        """A non-pylock format is free to use any output name."""
        pyproject = make_pyproject(tmp_path)
        out = tmp_path / "constraints.txt"
        with patch(
            "nab._resolve.resolve_for_targets", return_value=stub_resolve_result()
        ):
            lock(pyproject, output=out, format="requirements")
        assert out.exists()


class TestLockNonUtf8Text:
    """Text that will not encode as UTF-8 exits 1 with a message, not a traceback.

    Python decodes ``sys.argv`` and path arguments with ``surrogateescape`` on
    POSIX, so a byte that is not valid UTF-8 reaches the lock as a lone surrogate.
    """

    def test_argv_byte_exits_when_writing_the_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The recorded command line lands in ``[tool.nab]``, so the write fails."""
        pyproject = make_pyproject(tmp_path, "[project]\ndependencies = []\n")
        out = tmp_path / "pylock.toml"
        cache_dir = tmp_path / "cache-\udce9"

        with pytest.raises(SystemExit) as exc:
            lock(pyproject, output=out, offline=True, cache=False, cache_dir=cache_dir)

        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "cannot write output" in err
        assert "\\udce9" in err

        assert not out.exists()

    def test_argv_byte_exits_when_printing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Lock output rejects a path whose byte cannot be encoded as UTF-8.

        The stream uses ``surrogateescape``, as it can under the C or C.UTF-8 locale.
        """
        pyproject = make_pyproject(tmp_path, "[project]\ndependencies = []\n")
        cache_dir = tmp_path / "cache-\udce9"
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="utf-8", errors="surrogateescape")
        with (
            patch.object(sys, "stdout", stream),
            pytest.raises(SystemExit) as exc,
        ):
            lock(
                pyproject,
                output=Path("-"),
                offline=True,
                cache=False,
                cache_dir=cache_dir,
            )

        assert exc.value.code == 1
        assert "cannot write output" in capsys.readouterr().err

        stream.flush()
        assert raw.getvalue() == b""

    def test_any_unencodable_lock_text_exits(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The guard is on the write, so any unencodable field exits the same way.

        A directory name that is not valid UTF-8 reaches the packages table just
        as the command line reaches ``[tool.nab]``.
        """
        out = tmp_path / "pylock.toml"
        with pytest.raises(SystemExit) as exc:
            _emit_or_exit(lambda: atomic_write_text(out, 'directory = "src-\udce9"\n'))

        assert exc.value.code == 1
        assert "cannot write output" in capsys.readouterr().err

        assert not out.exists()

    def test_template_stages_are_discarded_on_unencodable_text(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """A tuple whose text will not encode leaves no staged file behind."""
        pyproject = make_universal_pyproject(tmp_path)
        out = tmp_path / "req-{python_version}.txt"
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=multi_tuple_universal_result(),
            ),
            patch(
                "nab._commands.lock.write_requirements_without_hashes",
                return_value="pkg @ file:///src-\udce9\n",
            ),
            pytest.raises(SystemExit) as exc,
        ):
            lock(pyproject, format="requirements-without-hashes", output=out)

        assert exc.value.code == 1
        assert "cannot write output" in capsys.readouterr().err

        assert not list(tmp_path.glob("*.tmp"))
        assert not list(tmp_path.glob("req-*.txt"))

    def test_requirements_format_still_locks(self, tmp_path: Path) -> None:
        """The requirements formats record no ``[tool.nab]``, so they still lock."""
        wheels = tmp_path / "wheels"
        wheels.mkdir()
        (wheels / "foo-1.0-py3-none-any.whl").write_bytes(sidecarless_wheel())
        pyproject = make_pyproject(
            tmp_path,
            '[project]\ndependencies = ["foo"]\n'
            '[[tool.nab.indexes]]\nname = "local"\n'
            f"url = {json.dumps(wheels.as_uri())}\n",
        )
        out = tmp_path / "requirements.txt"

        lock(
            pyproject,
            output=out,
            format="requirements",
            offline=True,
            cache=False,
            cache_dir=tmp_path / "cache-\udce9",
        )

        assert "foo==1.0" in out.read_text()


class TestEmitHelpers:
    """The emit helpers accept a lock input with no provenance.

    ``LockInput.provenance`` defaults to ``None``. A caller omits it to avoid
    a ``[tool.nab]`` block.
    """

    def test_emit_without_provenance(self, tmp_path: Path) -> None:
        out = tmp_path / "pylock.toml"
        _emit(_stub_lock_input(), output_format="pylock", output=out)
        # The output is a valid pylock without [tool.nab] provenance.
        text = out.read_text()
        assert 'lock-version = "1.0"' in text
        assert "[tool.nab]" not in text

    def test_emit_pylock_without_provenance(self, tmp_path: Path) -> None:
        tup = make_target()
        lock_input = LockInput(
            targets={tup.label: make_target_lock(tup, {"foo": V("1.0")})}
        )
        out = tmp_path / "pylock.toml"
        _emit_pylock(lock_input, output=out, default_output=Path("pylock.toml"))
        text = out.read_text()
        assert 'lock-version = "1.0"' in text

    def test_a_matrix_lock_reports_its_tuples(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two tuples may disagree on a version, so there is no diff to report."""
        first, second = make_target("3.11"), make_target("3.12")
        lock_input = LockInput(
            targets={
                first.label: make_target_lock(first, {"foo": V("1.0")}),
                second.label: make_target_lock(second, {"foo": V("2.0")}),
            }
        )
        _emit_pylock(
            lock_input,
            output=tmp_path / "pylock.toml",
            default_output=Path("pylock.toml"),
        )
        assert "(2 tuples)" in capsys.readouterr().err
