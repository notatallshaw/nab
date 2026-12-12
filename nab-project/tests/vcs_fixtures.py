"""Create completed checkouts using the index's clone API."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING
from unittest.mock import patch

from nab_index.vcs import prepare_clone
from nab_provider.sources.vcs_request import VcsRequest

if TYPE_CHECKING:
    from pathlib import Path


def _git(args: list[str], *, cwd: Path, **_kwargs: object) -> object:
    assert args[:2] in (["git", "init"], ["git", "fetch"], ["git", "checkout"])
    if args[1] == "init":
        (cwd / ".git").mkdir()
    return subprocess.CompletedProcess(args, 0)


def cached_git_checkout(cache_root: Path, repo: str, commit: str) -> Path:
    """Publish an empty checkout while substituting the external git commands."""
    request = VcsRequest("git", repo, commit, "")
    with patch.object(subprocess, "run", _git):
        return prepare_clone(cache_root, request, require_pin=True).path
