"""Create completed checkouts using the index's clone API."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING
from unittest.mock import patch

from nab_index.vcs import prepare_clone
from nab_provider.sources.vcs_request import VcsRequest

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path


class GitCommands:
    """Record the real clone sequence and provide the project's checked-out files."""

    def __init__(self, project: str | None = None) -> None:
        self.project = project
        self.commands: list[str] = []

    def __call__(
        self,
        args: list[str],
        *,
        cwd: Path,
        check: bool,
        env: Mapping[str, str],
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        del env, timeout
        assert check
        assert args[:2] in (["git", "init"], ["git", "fetch"], ["git", "checkout"])

        self.commands.append(args[1])
        if args[1] == "init":
            (cwd / ".git").mkdir()
        elif args[1] == "checkout" and self.project is not None:
            (cwd / "pyproject.toml").write_text(self.project, encoding="utf-8")

        return subprocess.CompletedProcess(args, 0)


def cached_git_checkout(cache_root: Path, repo: str, commit: str) -> Path:
    """Publish an empty checkout while substituting the external git commands."""
    request = VcsRequest("git", repo, commit, "")
    with patch.object(subprocess, "run", GitCommands()):
        return prepare_clone(cache_root, request, require_pin=True).path
