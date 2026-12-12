"""CLI selection, conflict diagnostics, and forked requirements output."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from nab.cli import run

if TYPE_CHECKING:
    from pathlib import Path


def _emitted_labels(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    body: str,
    selection: tuple[str, ...],
) -> list[str]:
    """The ``# label`` headers a ``nab lock`` over ``body`` prints for the selection.

    The requirements format labels one block per emitted target and omits the
    header when there is only one, so here the headers count the forks.
    """
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(body, encoding="utf-8")
    args = (
        "lock",
        str(pyproject),
        "--no-cache",
        "--offline",
        "--format",
        "requirements-without-hashes",
        "--output",
        "-",
        *selection,
    )

    status = run(args)

    captured = capsys.readouterr()
    assert status == 0, captured.err
    return [line for line in captured.out.splitlines() if line.startswith("# ")]


class TestCliSelection:
    """Selections combine unless a conflict requires separate resolves."""

    _EXTRAS = (
        '[project]\nname = "proj"\nversion = "0.1.0"\ndependencies = []\n'
        "[project.optional-dependencies]\n"
        "cpu = []\n"
        "gpu = []\n"
    )

    _CONFLICT = '[tool.nab]\nconflicts = [[{ extra = "cpu" }, { extra = "gpu" }]]\n'

    def test_selection_alone_is_one_union_resolve(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Two extras with no conflict declared resolve together."""
        labels = _emitted_labels(
            tmp_path, capsys, self._EXTRAS, ("--extras", "cpu", "gpu")
        )
        assert labels == []

    def test_co_selected_conflict_members_fork_the_resolve(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Declaring the same two extras exclusive resolves each separately."""
        labels = _emitted_labels(
            tmp_path, capsys, self._EXTRAS + self._CONFLICT, ("--extras", "cpu", "gpu")
        )
        assert labels == ["# host-extra-cpu", "# host-extra-gpu"]

    @pytest.mark.parametrize(
        ("configuration", "selection", "diagnostic_fields"),
        [
            pytest.param(
                _EXTRAS + 'all = ["proj[cpu]", "proj[gpu]"]\n' + _CONFLICT,
                ("--extras", "all"),
                ("'cpu'", "'gpu'", "[tool.nab].conflicts"),
                id="umbrella-extra",
            ),
            pytest.param(
                "[dependency-groups]\n"
                "black22 = []\n"
                "black23 = []\n"
                "[tool.nab]\n"
                'default-groups = ["black22", "black23"]\n'
                'conflicts = [[{ group = "black22" }, { group = "black23" }]]\n',
                (),
                ("'black22'", "'black23'", "default-groups"),
                id="default-groups",
            ),
        ],
    )
    def test_conflicting_selection_leaves_no_lock(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        configuration: str,
        selection: tuple[str, ...],
        diagnostic_fields: tuple[str, ...],
    ) -> None:
        pyproject = tmp_path / "pyproject.toml"
        pyproject.write_text(configuration, encoding="utf-8")
        output = tmp_path / "pylock.toml"

        status = run(
            (
                "lock",
                str(pyproject),
                "--offline",
                "--no-cache",
                "--output",
                str(output),
                *selection,
            )
        )

        captured = capsys.readouterr()
        assert status == 1
        assert not output.exists()
        assert not captured.out
        assert all(field in captured.err for field in diagnostic_fields)


class TestConflictForkingPolicies:
    """Exclusive conflicts fork co-selected groups."""

    _GROUPS = (
        '[project]\nname = "proj"\nversion = "0.1.0"\ndependencies = []\n'
        "[dependency-groups]\n"
        "a = []\n"
        "b = []\n"
    )

    def _body(self, policy: str) -> str:
        """The two-group project with ``a`` and ``b`` conflicting under ``policy``."""
        members = '[{ group = "a" }, { group = "b" }]'
        return (
            self._GROUPS
            + "[tool.nab]\n"
            + f'conflicts = [{{ members = {members}, policy = "{policy}" }}]\n'
        )

    def test_exactly_one_forks_co_selected_members(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An exclusive set resolves each co-selected member on its own."""
        labels = _emitted_labels(
            tmp_path, capsys, self._body("exactly-one"), ("--groups", "a", "b")
        )
        assert labels == ["# host-group-a", "# host-group-b"]

    def test_at_least_one_co_selection_stays_one_resolve(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """An at-least-one set permits co-selection, so the run does not fork."""
        labels = _emitted_labels(
            tmp_path, capsys, self._body("at-least-one"), ("--groups", "a", "b")
        )
        assert labels == []
