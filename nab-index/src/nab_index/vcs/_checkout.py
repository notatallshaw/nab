"""Materialize pinned VCS source trees.

Lands one commit under the cache root with ``git init``,
``git fetch --depth 1`` and ``git checkout FETCH_HEAD``. Mercurial pulls a
specific changeset and its ancestors. URL admission
lives upstream in :func:`nab_provider.sources.vcs_admission.admit_vcs_url`.

Cache layout under ``cache_root / "vcs"``:

    <repo-key>/<commit-sha>/

``repo-key`` is the first 16 hexadecimal characters of a SHA-256 over
the repository URL. Mercurial includes the ``hg+`` prefix in that key
so the backends have separate cache entries for the same URL.

``commit-sha`` is a concrete 40-character hash. Git resolves floating
refs via ``git ls-remote`` before fetching. The completion marker lives
in the backend's repository directory.
"""

from __future__ import annotations

__lazy_modules__ = (
    "hashlib",
    "nab_index.vcs._mercurial",
    "nab_index.vcs_request",
    "os",
    "pathlib",
    "shutil",
    "stat",
    "subprocess",
    "tempfile",
    "urllib.parse",
)

import hashlib
import logging
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..vcs_request import (
    FULL_GIT_SHA_RE,
    VcsClone,
    VcsCloneError,
    VcsRequest,
    is_mercurial_node,
    mercurial_transport,
)
from . import _mercurial

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = ["prepare_clone"]


logger = logging.getLogger("nab_index.vcs")


# Both clients initialize their control directory before the fetch.
# Only write this marker after the checkout and its checks succeed.
_COMPLETE_MARKER = "nab-complete"

# git applies no read timeout, so a remote that goes quiet after the handshake
# blocks forever.  git's own knobs are per-transport (``http.lowSpeed*`` is
# libcurl-only, ``GIT_SSH_COMMAND`` ssh-only) and neither reaches the ``git://``
# daemon protocol, so the bound goes on the subprocess.
_LS_REMOTE_TIMEOUT_SECONDS = 120

# A fetch gets the wider bound: a server can send nothing for minutes while it
# builds a large repo's pack.
_FETCH_TIMEOUT_SECONDS = 1800

# git reads these to pick which repository, and which of its refs, a command
# acts on, and they outrank ``cwd``.  git sets them itself around hooks, so an
# inherited one is not always deliberate.
_REPO_SELECTION_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
)


def _repo_key(repo_url: str) -> str:
    return hashlib.sha256(repo_url.encode("utf-8")).hexdigest()[:16]


def _is_local_repo(repo_url: str) -> bool:
    """Return True when ``repo_url`` reaches its repo through the filesystem.

    Offline means nab issues no network request of its own.  A ``file``
    URL is read by path, so it stays available offline whatever the
    authority says: git drops the authority outright on POSIX, and on
    Windows turns it into a UNC path, which is a filesystem call like
    any other.  Whether that path is backed by a local disk, NFS, or SMB
    is the operating system's business, the same as it is for a
    ``file:`` index.
    """
    return urlsplit(repo_url).scheme == "file"


def prepare_clone(
    cache_root: Path,
    request: VcsRequest,
    *,
    require_pin: bool,
    offline: bool = False,
) -> VcsClone:
    """Resolve ``request.ref`` to a full node and ensure a checkout exists.

    Mercurial always requires a complete changeset ID. For Git,
    ``require_pin=False`` permits resolving a floating ref with
    ``git ls-remote`` before a shallow fetch.

    ``offline`` withholds every call that would reach the remote: a
    complete cached clone is still served; anything else raises
    :class:`VcsCloneError`.  A ``file://`` repo is read through the
    filesystem rather than the network, so it still clones.

    Idempotent: a destination carrying the completion marker is reused
    without a fetch.  A fresh clone lands in a temporary sibling
    directory and is renamed into place only once fully checked out, so
    a concurrent or interrupted run never leaves a partial tree at the
    cache path.
    """
    if request.scheme == "hg":
        transport = mercurial_transport(request.repo_url)
        if not is_mercurial_node(request.ref):
            msg = "Mercurial sources require a full 40-character changeset ID"
            raise VcsCloneError(msg)
        return _prepare_at_node(
            cache_root,
            request,
            request.ref.lower(),
            repo_key=_repo_key(f"hg+{request.repo_url}"),
            checkout=_mercurial.checkout,
            may_reach_remote=not offline or transport == "file",
        )

    if request.scheme != "git":
        msg = f"unknown VCS backend {request.scheme!r}"
        raise VcsCloneError(msg)

    may_reach_remote = not offline or _is_local_repo(request.repo_url)
    sha = _resolve_sha(
        request, require_pin=require_pin, may_reach_remote=may_reach_remote
    )
    return _prepare_at_node(
        cache_root,
        request,
        sha,
        repo_key=_repo_key(request.repo_url),
        checkout=_shallow_clone,
        may_reach_remote=may_reach_remote,
    )


def _prepare_at_node(
    cache_root: Path,
    request: VcsRequest,
    sha: str,
    *,
    repo_key: str,
    checkout: Callable[[str, str, Path], None],
    may_reach_remote: bool,
) -> VcsClone:
    """Open a completed checkout or publish a verified temporary tree."""
    dest = cache_root / "vcs" / repo_key / sha
    marker = Path(f".{request.scheme}") / _COMPLETE_MARKER
    clone = VcsClone(path=dest, commit_sha=sha, subdirectory=request.subdirectory)

    try:
        if _clone_complete(dest / marker):
            return clone

        if not may_reach_remote:
            msg = f"no cached clone of {request.repo_url} @ {sha} (offline mode)"
            raise VcsCloneError(msg)

        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=dest.parent, prefix=f"{sha}.", suffix=".tmp", ignore_cleanup_errors=True
        ) as directory:
            stage = Path(directory)
            if dest.exists() and _recover_checkout(dest, stage, marker):
                return clone

            checkout(request.repo_url, sha, stage)

            try:
                (stage / marker).touch()
            except OSError as exc:
                msg = (
                    f"clone of {request.repo_url} @ {sha} "
                    f"could not be marked complete: {exc}"
                )
                raise VcsCloneError(msg) from exc

            _publish_checkout(stage, dest, marker)
    except OSError as exc:
        msg = f"clone cache entry for {request.repo_url} @ {sha} is unusable: {exc}"
        raise VcsCloneError(msg) from exc

    return clone


def _recover_checkout(dest: Path, stage: Path, marker: Path) -> bool:
    """Reuse a completed checkout or move a partial tree aside for cleanup."""
    if _clone_complete(dest / marker):
        return True

    # Never recursively delete the shared path. A peer could replace it
    # between the marker check and the first unlink.
    old = stage / "old"
    try:
        if not stat.S_ISDIR(dest.lstat().st_mode):
            msg = f"expected a checkout directory at {dest}"
            raise VcsCloneError(msg)

        dest.rename(old)
    except FileNotFoundError:
        return False

    # A peer may have published the tree we just moved. Restore it
    # unless we can confirm its marker is missing.
    try:
        ready = _clone_complete(old / marker)
    except OSError:
        _publish_checkout(old, dest, marker)
        raise

    if ready:
        _publish_checkout(old, dest, marker)
        return True

    shutil.rmtree(old)
    return False


def _publish_checkout(stage: Path, dest: Path, marker: Path) -> None:
    """Accept a competing checkout only when its completion marker is readable."""
    try:
        stage.rename(dest)
    except OSError as error:
        if not _clone_complete(dest / marker):
            msg = f"clone could not be moved into place at {dest}: {error}"
            raise VcsCloneError(msg) from error


def _clone_complete(marker: Path) -> bool:
    """Check for a regular marker file without hiding access errors."""
    # Path.is_file() also hides permission errors on newer Python versions.
    try:
        return stat.S_ISREG(marker.stat().st_mode)
    except FileNotFoundError:
        return False


def _resolve_sha(
    request: VcsRequest,
    *,
    require_pin: bool,
    may_reach_remote: bool = True,
) -> str:
    """Return a 40-char SHA for ``request.ref``.

    Raises when ``require_pin`` is True and ``ref`` is not already a
    SHA.  Otherwise consults ``git ls-remote`` to look up the ref, which
    ``may_reach_remote=False`` refuses: no cache holds a ref-to-SHA
    mapping.
    """
    if FULL_GIT_SHA_RE.fullmatch(request.ref):
        return request.ref.lower()

    if require_pin:
        msg = (
            f"refusing to resolve floating ref {request.ref!r} for"
            f" {request.repo_url!r}: vcs.require-pin is true"
        )
        raise VcsCloneError(msg)

    target = request.ref or "HEAD"
    if not may_reach_remote:
        msg = (
            f"cannot resolve ref {target!r} at {request.repo_url}"
            f" (offline mode): only a pinned commit resolves from cache"
        )
        raise VcsCloneError(msg)

    # Also request the peeled form: an exact-ref ls-remote omits the
    # companion refs/tags/<name>^{} line, so without it an annotated tag
    # would resolve to the tag object rather than the commit it points at.
    ls_remote_args = ["git", "ls-remote", request.repo_url, target, f"{target}^{{}}"]

    # Resolve from a scratch directory: git finds its repository by walking up
    # from the working directory, so a ``url.<base>.insteadOf`` rewrite in the
    # checkout nab was invoked from would resolve the ref at one repository
    # while the clone fetches the commit from another.
    try:
        with tempfile.TemporaryDirectory(
            prefix="nab-ls-remote-",
            ignore_cleanup_errors=True,
        ) as scratch:
            proc = subprocess.run(  # noqa: S603 - URL admission upstream
                ls_remote_args,
                check=True,
                capture_output=True,
                cwd=scratch,
                env=_git_env(Path(scratch)),
                timeout=_LS_REMOTE_TIMEOUT_SECONDS,
            )
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        msg = f"git ls-remote {request.repo_url} {target}: {exc}"
        raise VcsCloneError(msg) from exc

    # Ref names are byte strings, so the answer need not be text.  Refuse the
    # whole of it rather than pin a SHA from output that cannot be read.
    try:
        stdout = proc.stdout.decode()
    except UnicodeDecodeError as exc:
        msg = (
            f"git ls-remote {request.repo_url} {target}:"
            " matched a ref name that is not valid UTF-8"
        )
        raise VcsCloneError(msg) from exc

    lines = stdout.strip().splitlines()
    if not lines:
        msg = f"no ref {target!r} found at {request.repo_url}"
        raise VcsCloneError(msg)

    # ``git ls-remote`` advertises the tag-object SHA on the
    # ``refs/tags/<name>`` line for annotated tags, with the peeled
    # commit on a companion ``refs/tags/<name>^{}`` line.  Prefer the
    # peeled commit so the lock pins a commit, not a tag object.
    peeled = next((ln for ln in lines if ln.split()[-1].endswith("^{}")), None)
    chosen = peeled if peeled is not None else lines[0]

    sha = chosen.split()[0]
    if not FULL_GIT_SHA_RE.match(sha):
        msg = f"unexpected ls-remote output: {chosen!r}"
        raise VcsCloneError(msg)

    return sha


def _shallow_clone(repo_url: str, sha: str, dest: Path) -> None:
    """Shallow-clone ``repo_url`` at exactly ``sha`` to ``dest``.

    Uses ``git init`` + ``git fetch --depth 1`` to land precisely the
    chosen commit without pulling history.  Hosts that disallow
    direct sha fetch surface as a :class:`VcsCloneError` from the
    fetch step. The caller owns the temporary directory and completion marker.
    """
    env = _git_env(dest)

    init_args = ["git", "init", "--quiet"]
    fetch_args = ["git", "fetch", "--quiet", "--depth", "1", repo_url, sha]
    checkout_args = ["git", "checkout", "--quiet", "FETCH_HEAD"]

    try:
        subprocess.run(  # noqa: S603 - git is a runtime dep
            init_args,
            check=True,
            cwd=dest,
            env=env,
        )
        subprocess.run(  # noqa: S603 - URL admission upstream
            fetch_args,
            check=True,
            cwd=dest,
            env=env,
            timeout=_FETCH_TIMEOUT_SECONDS,
        )
        subprocess.run(  # noqa: S603 - git is a runtime dep
            checkout_args,
            check=True,
            cwd=dest,
            env=env,
        )
    except (
        OSError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
    ) as exc:
        msg = f"failed to clone {repo_url} @ {sha}: {exc}"
        raise VcsCloneError(msg) from exc


def _git_env(cwd: Path) -> dict[str, str]:
    """Return an environment for a git subprocess running in ``cwd``.

    Disables interactive prompts and any auto-detected user config so
    the clone fails fast on unauthenticated repos rather than hanging.
    Drops the inherited repo-selection variables and confines repository
    discovery to ``cwd``, so no surrounding checkout is found.
    """
    env = dict(os.environ)
    for name in _REPO_SELECTION_VARS:
        env.pop(name, None)

    # git stops the walk before a ceiling directory, so naming the parent
    # leaves ``cwd`` as the only place it can find a repository.
    env["GIT_CEILING_DIRECTORIES"] = str(cwd.resolve().parent)

    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_CONFIG_GLOBAL", "/dev/null")
    env.setdefault("GIT_CONFIG_SYSTEM", "/dev/null")
    return env
