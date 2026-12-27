"""Simulate Git commands while using the real checkout and cache code."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

import pytest

from nab_index.vcs import prepare_clone
from nab_index.vcs_request import VcsRequest

if TYPE_CHECKING:
    from collections.abc import Callable


class GitCall(NamedTuple):
    """A Git command and the options the checkout tests inspect."""

    args: list[str]
    git_env: dict[str, str]
    timeout: float | None


def record_git(
    monkeypatch: pytest.MonkeyPatch,
    *,
    refs: bytes | None = None,
    on_fetch: Callable[[Path], None] | None = None,
    project: str | None = None,
) -> list[GitCall]:
    """Record the subprocess inputs and simulate Git's effects on the checkout."""
    calls: list[GitCall] = []

    def run(
        cmd: list[str],
        *,
        cwd: str | Path,
        env: dict[str, str],
        check: bool,
        capture_output: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        if not check or cmd[0] != "git":
            pytest.fail(f"expected a checked Git command, got {cmd}")

        git_env = {
            name: value for name, value in env.items() if name.startswith("GIT_")
        }
        calls.append(GitCall(cmd, git_env, timeout))
        if refs is not None:
            if cmd[1] != "ls-remote" or not capture_output:
                pytest.fail(f"expected a ref lookup with captured output, got {cmd}")

            return subprocess.CompletedProcess(cmd, 0, refs)

        directory = Path(cwd)
        if cmd[1] == "init":
            (directory / ".git").mkdir()
        elif cmd[1] == "fetch":
            if on_fetch is not None:
                on_fetch(directory)
        elif cmd[1] == "checkout":
            if project is not None:
                (directory / "pyproject.toml").write_text(project, encoding="utf-8")
        else:
            pytest.fail(f"unexpected Git command {cmd}")

        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def cached_git_checkout(cache_root: Path, repo: str, commit: str) -> Path:
    """Publish an empty checkout, restoring any surrounding command recorder."""
    request = VcsRequest("git", repo, commit, "")
    with pytest.MonkeyPatch.context() as patch:
        record_git(patch)
        return prepare_clone(cache_root, request, require_pin=True).path
