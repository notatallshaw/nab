"""Identify the checkout that supplied the benchmark scripts."""

from __future__ import annotations

import hashlib
import os
import subprocess
from pathlib import Path
from typing import TypedDict, TypeGuard

BENCHMARKS_DIR = Path(__file__).resolve().parents[1]


class SourceState(TypedDict):
    """The Git revision and local changes observed at one point in a run."""

    commit: str | None
    dirty: bool
    diff_hash: str | None


def _is_hex_digest(value: object, lengths: set[int]) -> bool:
    return (
        isinstance(value, str)
        and len(value) in lengths
        and all(character in "0123456789abcdef" for character in value)
    )


def is_sha256(value: object) -> TypeGuard[str]:
    """Check the lowercase hexadecimal form used in benchmark reports."""
    return _is_hex_digest(value, {64})


def valid_source(value: object) -> TypeGuard[SourceState]:
    """Check a recorded checkout, including runs with local changes."""
    if not isinstance(value, dict) or frozenset(value) != SourceState.__required_keys__:
        return False

    commit = value["commit"]
    diff_hash = value["diff_hash"]
    dirty = value["dirty"]
    if type(dirty) is not bool:
        return False
    if commit is not None and not _is_hex_digest(commit, {40, 64}):
        return False
    if diff_hash is not None and not is_sha256(diff_hash):
        return False

    return dirty is True or (commit is not None and diff_hash is None)


def same_clean_source(start: object, end: object) -> TypeGuard[SourceState]:
    """Require both observations to identify the same unmodified checkout."""
    # Dictionary equality alone accepts zero in place of a false dirty flag.
    return (
        valid_source(start)
        and not start["dirty"]
        and valid_source(end)
        and start == end
    )


def _git(directory: Path, *arguments: str) -> bytes:
    """Read Git output as bytes so filenames and binary diffs round-trip."""
    return subprocess.check_output(  # noqa: S603 - paths follow -- in Git arguments
        ["git", *arguments], cwd=directory, stderr=subprocess.PIPE
    )


def get_git_commit(*, short: bool = False) -> str:
    """Return the benchmark checkout's full revision or its short result label."""
    options = ("--short",) if short else ()
    return _git(BENCHMARKS_DIR, "rev-parse", *options, "HEAD").decode("ascii").strip()


def get_git_source_state() -> SourceState:
    """Record the revision and changes to tracked and untracked files."""
    try:
        commit = get_git_commit()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return {"commit": None, "dirty": True, "diff_hash": None}

    try:
        root_bytes = _git(BENCHMARKS_DIR, "rev-parse", "--show-toplevel")
        root = Path(os.fsdecode(root_bytes.removesuffix(b"\n")))
        status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        if not status:
            return {"commit": commit, "dirty": False, "diff_hash": None}

        diff = _git(root, "diff", "--binary", "HEAD", "--")
        untracked = _git(root, "ls-files", "--others", "--exclude-standard", "-z")
        digest = hashlib.sha256(status + b"\0" + diff + b"\0")
        for path in untracked.split(b"\0"):
            if path:
                digest.update(
                    path + b"\0" + _git(root, "hash-object", "--", os.fsdecode(path))
                )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return {"commit": commit, "dirty": True, "diff_hash": None}

    return {"commit": commit, "dirty": True, "diff_hash": digest.hexdigest()}
