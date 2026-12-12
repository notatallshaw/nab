from __future__ import annotations

import asyncio
import contextlib
import gc
import importlib.metadata
import io
import logging
import sys
import sysconfig
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from nab import _version as nab_version
from nab import output as nab_output
from nab._commands.download import download
from nab._commands.lock import (
    lock,
)
from nab._resolve import (
    resolve_or_exit,
)
from nab.cli import _system_exit_status, main, run
from nab.output import Printer, ProgressReporter, Verbosity
from nab_index.http.httpx import HttpxAsyncTransport
from nab_index.http.httpx2 import Httpx2AsyncTransport
from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_project.download import DownloadResult
from nab_project.fetch.coordinator import DEFAULT_MAX_CONCURRENCY
from nab_project.inputs import ResolveInputs
from nab_project.resolve import (
    ResolveResult,
)
from nab_provider.targets.model import ResolveTarget
from nab_resolver.errors import ResolutionError

from .support import lock_cli, make_pyproject, run_cli, stub_resolve_result

GREEN = "\033[32m"

YELLOW = "\033[33m"

RESET = "\033[0m"


@pytest.mark.parametrize("command", [lock, download])
@pytest.mark.parametrize("key", ["sys_platform", "project"])
def test_resolver_lookup_error_keeps_its_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: Callable[..., object],
    key: str,
) -> None:
    pyproject = make_pyproject(tmp_path)
    with (
        patch("nab._resolve.resolve_for_targets", side_effect=KeyError(key)),
        pytest.raises(SystemExit, match="1"),
    ):
        command(pyproject, offline=True, cache=False)
    err = capsys.readouterr().err
    assert key in err
    assert "has no [project] table" not in err
    assert "has no [project].dependencies" not in err


def _command_help(command: str) -> str:
    """What ``nab <command> --help`` prints."""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        run_cli(command, "--help")
    return buf.getvalue()


class TestHelpText:
    """A negatable boolean shows its pair, and no double negation."""

    @pytest.mark.parametrize("command", ["lock", "download", "config"])
    def test_the_page_shows_the_value_and_the_bare_forms(self, command: str) -> None:
        assert "--offline [{True,False}] / --no-offline" in _command_help(command)

    def test_lock_cache_flag_has_no_double_negative(self) -> None:
        help_text = _command_help("lock")
        assert "--no-no-cache" not in help_text
        assert "--cache / --no-cache" in help_text

    def test_lock_workspace_discovery_has_no_double_negative(self) -> None:
        help_text = _command_help("lock")
        assert "--no-no-workspace-discovery" not in help_text
        assert "--workspace-discovery / --no-workspace-discovery" in help_text

    def test_emit_workspace_has_no_double_negative(self) -> None:
        """It is declared non-negatable, so ``--no-no-emit-workspace`` is gone."""
        help_text = _command_help("lock")
        assert "--no-no-emit-workspace" not in help_text
        assert "--no-emit-workspace " in help_text

    def test_lock_help_explains_output_defaults_and_universal_templates(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "defaults to pylock.toml or requirements.txt" in help_text
        for variable in ("{python_version}", "{platform_id}", "{selection}"):
            assert variable in help_text
        assert "must render uniquely for every target" in help_text

    def test_lock_help_distinguishes_requirements_hash_lines(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "requirements with index-pin hash lines" in help_text
        assert "requirements without them" in help_text

    def test_lock_help_explains_build_requirements_output(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "defaults to pylock.build.toml or build-requirements.txt" in help_text

    def test_lock_help_explains_omitted_workspace_pins(self) -> None:
        help_text = " ".join(_command_help("lock").split())
        assert "omit workspace pins but keep members in resolution" in help_text
        assert "outside a hashed-requirements run" in help_text

    def test_download_cache_flag_has_no_double_negative(self) -> None:
        help_text = _command_help("download")
        assert "--no-no-cache" not in help_text
        assert "--no-cache" in help_text


class _Tty(io.StringIO):
    """A stream stand-in that claims to be a terminal."""

    def isatty(self) -> bool:
        return True


class TestPaintedEagerOutput:
    """Which stream the page and the refusal each ask about colour.

    ``conftest`` sets ``NO_COLOR``, so a case that wants paint either says
    ``--color always`` or clears the variable.
    """

    @staticmethod
    def _eager(*arguments: str, status: int = 0) -> tuple[str, str]:
        """Run one eager line over terminal streams; return stdout and stderr."""
        out, err = _Tty(), _Tty()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            assert run(arguments) == status
        return out.getvalue(), err.getvalue()

    def test_color_always_reaches_the_page_through_the_short_circuit(self) -> None:
        """The flag is read before ``--help`` ends the line, and beats NO_COLOR."""
        page, _err = self._eager("--color", "always", "--help")

        assert page.startswith("\033[1mUsage:\033[0m nab ")
        assert "\033[36m-q\033[0m, \033[36m--quiet\033[0m" in page

    def test_color_always_reaches_a_refusal_the_walk_never_finished(self) -> None:
        """A refusal reads ``--color`` too, though the line was never understood."""
        _page, refusal = self._eager("lock", "--color", "always", "--nope", status=2)

        assert refusal.startswith("\033[31mnab lock:\033[0m ")

    def test_color_never_leaves_a_refusal_plain_on_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--color never`` beats the terminal, the same as it does for a page."""
        monkeypatch.delenv("NO_COLOR")

        _page, refusal = self._eager("lock", "--color", "never", "--nope", status=2)

        assert "\033[" not in refusal

    def test_a_flag_after_the_command_reaches_the_command_page(self) -> None:
        page, _err = self._eager("lock", "--color", "always", "--help")

        assert page.startswith("\033[1mUsage:\033[0m nab lock ")

    def test_no_color_leaves_the_page_plain_on_a_terminal(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("FORCE_COLOR", "1")

        page, _err = self._eager("--no-color", "--help")

        assert "\033" not in page

    def test_no_color_wins_over_a_terminal_with_no_flag(self) -> None:
        """``conftest``'s ``NO_COLOR`` is the environment half of the rule."""
        page, _err = self._eager("--help")

        assert "\033" not in page

    def test_a_terminal_and_no_variable_paints_the_page(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_COLOR")

        page, _err = self._eager("--help")

        assert page.startswith("\033[1mUsage:\033[0m")

    def test_a_refusal_paints_its_leading_token_red(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("NO_COLOR")

        _page, refusal = self._eager("lock", "--outupt", status=2)

        assert refusal.startswith("\033[31mnab lock:\033[0m ")
        assert "try: use '\033[36m--output\033[0m'" in refusal

    def test_each_stream_is_asked_on_its_own(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A page piped to a file is plain while the terminal beside it is not."""
        monkeypatch.delenv("NO_COLOR")
        piped, terminal = io.StringIO(), _Tty()

        with contextlib.redirect_stdout(piped), contextlib.redirect_stderr(terminal):
            assert run(("--help",)) == 0
            assert run(("--nope",)) == 2

        assert "\033" not in piped.getvalue()
        assert terminal.getvalue().startswith("\033[31mnab:\033[0m ")


class TestEagerLinesIgnoreVerbosityFromTheEnvironment:
    """``--version`` and ``--help`` answer over a ``NAB_VERBOSITY`` others refuse.

    ``--help`` still reads the environment for colour; it is verbosity alone
    that neither command consults.
    """

    @pytest.fixture(autouse=True)
    def _rejected_verbosity(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("NAB_VERBOSITY", "bogus")

    def test_version_answers_over_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert run(("--version",)) == 0
        assert capsys.readouterr().out.startswith("nab ")

    def test_help_answers_over_it(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert run(("--help",)) == 0
        assert capsys.readouterr().out.startswith("Usage: nab ")

    def test_a_command_that_reads_it_refuses(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert run(("cache", "dir")) == 2
        assert "NAB_VERBOSITY" in capsys.readouterr().err


class TestLayeredRunKnobSurface:
    """Help and configuration agree on the values these flags take.

    When a flag is absent, configuration supplies its effective value.
    """

    def test_http_backend_shows_its_backends(self) -> None:
        for command in ("lock", "download", "config"):
            assert "--http-backend {urllib3,httpx,httpx2}" in _command_help(command)

    def test_max_concurrency_takes_a_number(self) -> None:
        for command in ("download", "config"):
            assert "--max-concurrency INT" in _command_help(command)

    def test_project_scalar_override_shows_its_choices(self) -> None:
        for command in ("lock", "download", "config"):
            help_text = _command_help(command)
            assert "--project-mode {specific,universal}" in help_text
            assert "--project-build-policy {never,build-local,build-remote}" in (
                help_text
            )

    def test_project_array_override_is_repeatable_single_value(self) -> None:
        for command in ("lock", "download", "config"):
            assert "--project-constraint STR" in _command_help(command)

    def test_http_backend_value_reaches_transport(self, tmp_path: Path) -> None:
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=stub_resolve_result(pins={}),
            ),
            patch("nab._commands.lock.write_lock"),
            patch("nab._resolve.make_transport") as mock_transport,
        ):
            lock_cli(
                str(pyproject),
                "--http-backend",
                "httpx",
                "--output",
                str(tmp_path / "pylock.toml"),
            )
        assert mock_transport.call_args.args[0] == "httpx"

    @pytest.mark.parametrize("command", ["lock", "download"])
    @pytest.mark.parametrize(
        ("backend", "transport_type"),
        [
            ("urllib3", Urllib3AsyncTransport),
            ("httpx", HttpxAsyncTransport),
            ("httpx2", Httpx2AsyncTransport),
        ],
    )
    def test_build_dependencies_receive_the_selected_backend(
        self, tmp_path: Path, command: str, backend: str, transport_type: type
    ) -> None:
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                return_value=stub_resolve_result(pins={}),
            ) as resolve,
            patch("nab._commands.lock.write_lock"),
            patch(
                "nab._commands.download.download_lock",
                return_value=DownloadResult(written=(), skipped=()),
            ),
        ):
            assert (
                run(
                    (
                        command,
                        str(pyproject),
                        "--http-backend",
                        backend,
                        "--output",
                        str(tmp_path / "pylock.toml"),
                    )
                )
                == 0
            )

        factory = resolve.call_args.kwargs["build_transport_factory"]
        assert factory is not None
        first, second = factory(), factory()
        try:
            assert isinstance(first, transport_type)
            assert isinstance(second, transport_type)
            assert first is not second
        finally:
            asyncio.run(first.aclose())
            asyncio.run(second.aclose())


class TestPackageVersion:
    """Tests for nab._version.__version__ and the python -m nab entry point."""

    def test_version_literal_matches_the_installed_metadata(self) -> None:
        """The literal tracks the version the distribution declares."""
        assert nab_version.__version__ == importlib.metadata.version("nab")


class TestMain:
    """Tests for the main() entry point."""

    def test_a_line_naming_no_command_is_refused(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with pytest.raises(SystemExit) as info:
            main([])

        assert info.value.code == 2
        assert "a command is required" in capsys.readouterr().err

    def test_a_resume_reaches_the_command_module_import(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``main`` forwards the callback the whole way down to the dispatch."""
        resumed: list[int] = []

        main(
            ["cache", "dir", "--cache-dir", str(tmp_path)],
            resume=lambda: resumed.append(1),
        )

        assert resumed == [1]
        assert capsys.readouterr().out == f"{tmp_path}\n"

    def test_a_line_that_short_circuits_leaves_the_resume_to_its_caller(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--version`` imports no command module, so nothing resumes here."""
        resumed: list[int] = []

        main(["--version"], resume=lambda: resumed.append(1))

        assert resumed == []
        assert capsys.readouterr().out.startswith("nab ")

    def test_version_flag_prints_and_returns(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``--version`` prints ``nab <version>`` and loads no command."""
        main(["--version"])

        captured = capsys.readouterr()
        assert captured.out == f"nab {nab_version.__version__}\n"

    def test_short_version_flag(self, capsys: pytest.CaptureFixture[str]) -> None:
        """``-V`` is the short alias for ``--version``."""
        main(["-V"])

        assert capsys.readouterr().out.startswith("nab ")

    def test_keyboard_interrupt_aborts_clean(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Ctrl-C inside the command reports an interrupt and exits 130."""
        with (
            patch("nab._cli.dispatch.dispatch", side_effect=KeyboardInterrupt),
            pytest.raises(SystemExit) as info,
        ):
            main(["cache", "dir"])

        assert info.value.code == 130
        assert "error: interrupted" in capsys.readouterr().err

    def test_bad_color_flag_exits_two(self, capsys: pytest.CaptureFixture[str]) -> None:
        """A malformed --color value is refused before the command runs."""
        with pytest.raises(SystemExit) as info:
            main(["--color", "rainbow", "lock"])

        assert info.value.code == 2
        assert "invalid value 'rainbow'" in capsys.readouterr().err

    def test_resolve_without_progress_reporter(self, tmp_path: Path) -> None:
        """Resolving without a progress reporter skips the clear step."""
        pyproject = make_pyproject(tmp_path)
        with patch(
            "nab._resolve.resolve_for_targets",
            return_value=stub_resolve_result(pins={}),
        ):
            result = resolve_or_exit(
                pyproject,
                inputs=ResolveInputs(),
                targets=(ResolveTarget.for_host(),),
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert result.success

    @pytest.fixture
    def standalone_collector(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Exercise the collector policy used by the process entry point."""
        monkeypatch.setattr("nab._entry.process_owns_collector", True)

    @pytest.mark.parametrize("enabled", [True, False])
    @pytest.mark.usefixtures("restored_gc_state")
    def test_embedded_lock_preserves_collector_policy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enabled: bool
    ) -> None:
        path = make_pyproject(tmp_path, '[project]\nname="example"\nversion="1"\n')
        if enabled:
            gc.enable()
        else:
            gc.disable()

        def unexpected_freeze() -> None:
            pytest.fail("an embedded lock froze the host's objects")

        monkeypatch.setattr(gc, "freeze", unexpected_freeze, raising=False)
        assert run(("lock", str(path), "--no-cache", "--offline", "--output", "-")) == 0
        assert gc.isenabled() is enabled

    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_pauses_the_collector(self, tmp_path: Path) -> None:
        """The cyclic collector is off while the resolver runs, back on after."""
        pyproject = make_pyproject(tmp_path)
        enabled_during: list[bool] = []

        def record_gc_state(*args: object, **kwargs: object) -> ResolveResult:
            enabled_during.append(gc.isenabled())
            return stub_resolve_result(pins={})

        with patch("nab._resolve.resolve_for_targets", side_effect=record_gc_state):
            resolve_or_exit(
                pyproject,
                inputs=ResolveInputs(),
                targets=(ResolveTarget.for_host(),),
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert enabled_during == [False]
        assert gc.isenabled()

    @pytest.mark.skipif(
        sysconfig.get_config_var("Py_GIL_DISABLED") == 1,
        reason="requires generational garbage collection",
    )
    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_promotes_what_it_allocated(self, tmp_path: Path) -> None:
        """Objects the resolve allocated end in generation 2, not generation 0."""
        pyproject = make_pyproject(tmp_path)
        allocated: list[object] = []

        def allocate_tracked(*args: object, **kwargs: object) -> ResolveResult:
            """Stand in for the resolve, leaving one tracked object behind."""
            allocated.append(["resolve", "graph"])
            return stub_resolve_result(pins={})

        # Zeroed generation counters keep the collection the re-enable triggers
        # at generation 1, so without the promotion the object cannot reach
        # generation 2 on the session's own schedule.
        gc.collect()

        with patch("nab._resolve.resolve_for_targets", side_effect=allocate_tracked):
            resolve_or_exit(
                pyproject,
                inputs=ResolveInputs(),
                targets=(ResolveTarget.for_host(),),
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )

        # gc.get_objects allocates, and a collection it triggers would move the
        # object out of the generation the resolve left it in.
        gc.disable()

        graph = allocated[0]

        assert not any(obj is graph for obj in gc.get_objects(generation=0))
        assert any(obj is graph for obj in gc.get_objects(generation=2))

    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_without_gc_freeze_still_reenables_the_collector(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The collector comes back on an interpreter without ``gc.freeze``.

        The resolve fails here because the promotion sits in a ``finally``: an
        ``AttributeError`` raised there would replace the ``ResolutionError``,
        and the command would print a traceback instead of exiting 1.
        """
        monkeypatch.delattr(gc, "freeze")
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("no solution"),
            ),
            pytest.raises(SystemExit),
        ):
            resolve_or_exit(
                pyproject,
                inputs=ResolveInputs(),
                targets=(ResolveTarget.for_host(),),
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert gc.isenabled()

    @pytest.mark.usefixtures("restored_gc_state", "standalone_collector")
    def test_resolve_reenables_the_collector_on_failure(self, tmp_path: Path) -> None:
        """A resolve that exits on an error still leaves the collector enabled."""
        pyproject = make_pyproject(tmp_path)
        with (
            patch(
                "nab._resolve.resolve_for_targets",
                side_effect=ResolutionError("no solution"),
            ),
            pytest.raises(SystemExit),
        ):
            resolve_or_exit(
                pyproject,
                inputs=ResolveInputs(),
                targets=(ResolveTarget.for_host(),),
                cache_dir=None,
                offline=False,
                transport=MagicMock(),
                failure_prefix="cannot lock",
                max_concurrency=DEFAULT_MAX_CONCURRENCY,
            )
        assert gc.isenabled()


class TestClosedStandardStreams:
    """Exercise missing streams and their restoration for in-process callers."""

    def test_lost_diagnostics_only_affect_the_current_call(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)
        with pytest.raises(SystemExit) as error:
            main(["unknown-command"])
        assert error.value.code == 120
        assert sys.stderr is None

        main(["--version"])
        assert capsys.readouterr().out == f"nab {nab_version.__version__}\n"
        assert sys.stderr is None

    @pytest.mark.parametrize("detached", [False, True], ids=["closed", "detached"])
    def test_run_with_an_unavailable_stdout_returns_write_failure(
        self, monkeypatch: pytest.MonkeyPatch, *, detached: bool
    ) -> None:
        stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
        if detached:
            stream.detach().close()
        else:
            stream.close()
        monkeypatch.setattr(sys, "stdout", stream)
        assert run(("--help",)) == 120
        assert sys.stdout is stream

    def test_empty_write_to_missing_stderr_keeps_success(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)

        def empty_write() -> None:
            sys.stderr.write("")

        assert run(("cache", "dir", "--cache-dir", str(tmp_path)), empty_write) == 0
        assert sys.stderr is None

    def test_redirected_stderr_is_restored_after_an_exception(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)

        def interrupted() -> None:
            raise RuntimeError("callback failed")

        with pytest.raises(RuntimeError, match="callback failed"):
            run(("cache", "dir", "--cache-dir", str(tmp_path)), interrupted)
        assert sys.stderr is None


class TestSystemExitStatus:
    """Tests for mapping a ``SystemExit`` code to a process status."""

    def test_text_exit_without_stderr_reports_lost_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)
        assert _system_exit_status("boom") == 120

    def test_text_exit_with_unencodable_stderr_reports_lost_output(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
        monkeypatch.setattr(sys, "stderr", stream)
        assert _system_exit_status("café") == 120

    def test_bare_exit_is_zero(self) -> None:
        """``sys.exit()`` raises ``SystemExit(None)``, which means success."""
        assert _system_exit_status(None) == 0

    def test_integer_passes_through(self) -> None:
        """``sys.exit(3)`` becomes exit status 3."""
        assert _system_exit_status(3) == 3

    def test_message_prints_and_exits_one(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """``os._exit`` skips the handling CPython gives a string code."""
        assert _system_exit_status("boom") == 1
        assert capsys.readouterr().err == "boom\n"


class _TtyStderr(io.StringIO):
    """A stderr stand-in that claims to be a terminal, so progress is allowed."""

    def isatty(self) -> bool:
        return True


class TestMainWiresOutputOptions:
    """main() turns the parsed global output flags into the run's output state.

    test_output.py covers the flags and the ``NAB_*`` variables on their own.
    These run the real entry point, so which parsed option reaches the printer
    and the log handler is pinned too.
    """

    def _run_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *flags: str
    ) -> tuple[Printer, _TtyStderr]:
        """Run ``main()`` over a stubbed lock; return its printer and stderr."""
        pyproject = make_pyproject(tmp_path)
        arguments = [
            *flags,
            "lock",
            str(pyproject),
            "--output",
            str(tmp_path / "pylock.toml"),
        ]

        stderr = _TtyStderr()
        monkeypatch.setattr(sys, "stderr", stderr)

        printers: list[Printer] = []

        def resolve(*_args: object, **_kwargs: object) -> ResolveResult:
            printers.append(nab_output.printer())
            logger = logging.getLogger("nab_project")
            logger.debug("engine debug")
            logger.info("engine detail")
            logger.warning("engine note")
            return stub_resolve_result(pins={})

        with (
            patch("nab._resolve.resolve_for_targets", side_effect=resolve),
            patch("nab._commands.lock.write_lock"),
        ):
            main(arguments)

        (printer,) = printers
        return printer, stderr

    def test_default_run_reports_the_written_lockfile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With no flags the run summary reaches stderr at the normal level."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.verbosity is Verbosity.NORMAL
        assert "Wrote" in stderr.getvalue()

    def test_quiet_drops_the_run_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``-q`` puts the printer below the level ``done()`` writes at."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "-q")
        assert printer.verbosity is Verbosity.QUIET
        assert "Wrote" not in stderr.getvalue()

    def test_default_run_keeps_the_engine_at_warning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without ``-v`` an engine INFO record is dropped and a WARNING shows."""
        _printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert "engine detail" not in stderr.getvalue()
        assert "warning: engine note" in stderr.getvalue()

    def test_debug_verbosity_lowers_the_engine_log_level(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``-vv`` reaches both the log handler and printer."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "-vv")
        assert printer.verbosity is Verbosity.DEBUG
        assert "engine debug" in stderr.getvalue()

    def test_color_always_paints_the_run_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--color always`` reaches the printer and overrides ``NO_COLOR``."""
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "--color", "always")
        assert printer.color_enabled is True
        assert f"{GREEN}Wrote{RESET}" in stderr.getvalue()

    def test_color_always_reaches_the_log_handler(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The handler is installed with the printer's colour decision."""
        _printer, stderr = self._run_lock(tmp_path, monkeypatch, "--color", "always")
        assert f"{YELLOW}warning:{RESET} engine note" in stderr.getvalue()

    def test_log_records_stay_plain_with_color_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With colour off the handler emits a plain ``warning:`` token."""
        _printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert "warning: engine note" in stderr.getvalue()
        assert "\033[" not in stderr.getvalue()

    def test_no_color_leaves_the_run_summary_plain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An explicit color flag wins over ``FORCE_COLOR``."""
        monkeypatch.delenv("NO_COLOR")
        monkeypatch.setenv("FORCE_COLOR", "1")
        printer, stderr = self._run_lock(tmp_path, monkeypatch, "--no-color")
        assert printer.color_enabled is False
        assert "\033[" not in stderr.getvalue()

    def test_progress_allowed_on_a_terminal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A normal-level run against a tty stderr allows the progress line."""
        printer, _stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.progress_allowed is True

    def test_no_progress_flag_blocks_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-progress`` reaches the printer's progress condition."""
        printer, _stderr = self._run_lock(tmp_path, monkeypatch, "--no-progress")
        assert printer.progress_allowed is False

    def test_env_verbosity_reaches_the_printer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_VERBOSITY`` applies, so ``main`` reads the real environment."""
        monkeypatch.setenv("NAB_VERBOSITY", "debug")
        printer, stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.verbosity is Verbosity.DEBUG
        assert "engine debug" in stderr.getvalue()

    def test_env_no_progress_blocks_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``NAB_NO_PROGRESS`` blocks the progress line without a flag."""
        monkeypatch.setenv("NAB_NO_PROGRESS", "1")
        printer, _stderr = self._run_lock(tmp_path, monkeypatch)
        assert printer.progress_allowed is False


class TestProgressReachesTheResolve:
    """``nab lock`` and ``nab download`` hand the resolve a progress reporter.

    test_output.py covers the reporter and the flags that decide whether it
    draws; nab-project's TestProgressReporting covers the sink
    ``resolve_for_targets`` threads to the coordinator. These run the real
    entry point against a terminal stderr, so the hand-off between the two is
    pinned as well.
    """

    def _run_main(
        self,
        monkeypatch: pytest.MonkeyPatch,
        argv: list[str],
        command_patch: AbstractContextManager[object],
    ) -> tuple[list[ProgressReporter | None], str]:
        """Run ``main()`` over ``argv`` with stderr a terminal.

        Returns the reporters the resolve was handed, ``None`` for a command
        that passed none, and everything the run wrote to stderr.
        """
        received: list[ProgressReporter | None] = []

        def resolve(
            *_args: object,
            progress: ProgressReporter | None = None,
            **_kwargs: object,
        ) -> ResolveResult:
            """Stand in for ``resolve_for_targets``, driving the reporter.

            One fetch is enough: repaints are throttled, so a second would
            not reach stderr.
            """
            received.append(progress)
            if progress is not None:
                progress.on_fetch()
            return stub_resolve_result(pins={})

        stderr = _TtyStderr()
        monkeypatch.setattr(sys, "stderr", stderr)

        with (
            patch("nab._resolve.resolve_for_targets", side_effect=resolve),
            command_patch,
        ):
            main(argv)

        return received, stderr.getvalue()

    def test_lock_reporter_draws_the_resolve_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``nab lock`` paints the live resolve line on a terminal stderr."""
        pyproject = make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            ["lock", str(pyproject), "--output", str(tmp_path / "pylock.toml")],
            patch("nab._commands.lock.write_lock"),
        )

        assert len(received) == 1
        assert isinstance(received[0], ProgressReporter)

        assert "Resolving... 1 fetched, 0 pinned" in stderr

    def test_download_reporter_draws_the_resolve_line(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``nab download`` paints the same live line while it resolves."""
        pyproject = make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            ["download", str(pyproject), "--output", str(tmp_path / "vendor")],
            patch(
                "nab._commands.download.download_lock",
                return_value=DownloadResult(written=(), skipped=()),
            ),
        )

        assert len(received) == 1
        assert isinstance(received[0], ProgressReporter)

        assert "Resolving... 1 fetched, 0 pinned" in stderr

    def test_no_progress_keeps_lock_from_drawing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-progress`` reaches the reporter ``nab lock`` hands over."""
        pyproject = make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            [
                "--no-progress",
                "lock",
                str(pyproject),
                "--output",
                str(tmp_path / "pylock.toml"),
            ],
            patch("nab._commands.lock.write_lock"),
        )

        assert isinstance(received[0], ProgressReporter)
        assert "Resolving..." not in stderr

    def test_no_progress_keeps_download_from_drawing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``--no-progress`` reaches the reporter ``nab download`` hands over."""
        pyproject = make_pyproject(tmp_path)
        received, stderr = self._run_main(
            monkeypatch,
            [
                "--no-progress",
                "download",
                str(pyproject),
                "--output",
                str(tmp_path / "vendor"),
            ],
            patch(
                "nab._commands.download.download_lock",
                return_value=DownloadResult(written=(), skipped=()),
            ),
        )

        assert isinstance(received[0], ProgressReporter)
        assert "Resolving..." not in stderr

    def test_line_is_wiped_when_the_resolve_ends(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The live line is cleared, not left on the terminal.

        ``--output -`` sends the lock to stdout, so the wipe is the last
        thing written to stderr.
        """
        pyproject = make_pyproject(tmp_path)
        _received, stderr = self._run_main(
            monkeypatch,
            ["lock", str(pyproject), "--output", "-"],
            patch("nab._commands.lock.write_lock", return_value=""),
        )

        assert "Resolving... 1 fetched, 0 pinned" in stderr
        assert stderr.endswith("\r\033[K")
