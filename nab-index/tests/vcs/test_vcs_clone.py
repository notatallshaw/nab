"""Git ref resolution, checkout creation and cache reuse."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple, NoReturn
from unittest.mock import Mock

import pytest

from nab_index.vcs import prepare_clone
from nab_index.vcs._checkout import (
    _COMPLETE_MARKER,
    _REPO_SELECTION_VARS,
    _clone_complete,
    _repo_key,
    _resolve_sha,
)
from nab_index.vcs_request import VcsCloneError, VcsRequest


def _checkout_path(
    cache_root: Path, request: VcsRequest, sha: str | None = None
) -> Path:
    """Locate a pinned checkout using the same repository key as the cache."""
    url = request.repo_url
    key = _repo_key(f"hg+{url}" if request.scheme == "hg" else url)
    return cache_root / "vcs" / key / (sha or request.ref)


def _mark_complete(clone_dir: Path) -> None:
    """Fabricate a finished cached clone the way ``prepare_clone`` leaves one."""
    (clone_dir / ".git").mkdir(parents=True, exist_ok=True)
    (clone_dir / ".git" / _COMPLETE_MARKER).touch()


class _GitCall(NamedTuple):
    args: list[str]
    git_env: dict[str, str]
    timeout: float | None


def _record_git(
    monkeypatch: pytest.MonkeyPatch,
    *,
    refs: bytes | None = None,
    on_fetch: Callable[[Path], None] | None = None,
    project: str | None = None,
) -> list[_GitCall]:
    """Record the subprocess inputs and simulate Git's effects on the checkout."""
    calls: list[_GitCall] = []

    def run(
        cmd: list[str],
        *,
        cwd: str | Path,
        env: dict[str, str],
        check: bool,
        capture_output: bool = False,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        assert check
        git_env = {
            name: value for name, value in env.items() if name.startswith("GIT_")
        }
        calls.append(_GitCall(cmd, git_env, timeout))
        if refs is not None:
            assert cmd[:2] == ["git", "ls-remote"]
            assert capture_output
            return subprocess.CompletedProcess(cmd, 0, refs)

        directory = Path(cwd)
        if cmd[:2] == ["git", "init"]:
            (directory / ".git").mkdir()
        elif cmd[:2] == ["git", "fetch"] and on_fetch is not None:
            on_fetch(directory)
        elif cmd[:2] == ["git", "checkout"] and project is not None:
            (directory / "pyproject.toml").write_text(project)

        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


# One per transport git can speak, including the ``git://`` daemon protocol
# that no client-side git config reaches.
_STALLED_REPO_URLS = [
    "https://example.invalid/x/y.git",
    "ssh://git@example.invalid/x/y.git",
    "git://example.invalid/x/y.git",
]


def _refuse_git(*_args: object, **_kwargs: object) -> NoReturn:
    """Stand in for git on a path that must not shell out at all."""
    msg = "unexpected Git subprocess"
    raise AssertionError(msg)


def _stalled_remote(
    cmd: list[str], *, cwd: str | Path, timeout: float | None = None, **_options: object
) -> subprocess.CompletedProcess[bytes]:
    """Stand in for git talking to a remote that goes quiet after the handshake."""
    if cmd[1] in {"ls-remote", "fetch"}:
        if timeout is None or timeout <= 0:
            msg = f"unbounded git {cmd[1]} hangs on a stalled remote"
            raise AssertionError(msg)

        raise subprocess.TimeoutExpired(cmd, timeout)

    if cmd[1] == "init":
        (Path(cwd) / ".git").mkdir()
    return subprocess.CompletedProcess(cmd, 0)


class TestResolveSha:
    def test_pin_already_sha_returns_unchanged(self) -> None:
        sha = "a" * 40
        req = VcsRequest("git", "https://x", sha, "")
        assert _resolve_sha(req, require_pin=True) == sha

    @pytest.mark.parametrize("ref", ["main", "a" * 40 + "\n"])
    def test_floating_under_pin_raises(self, ref: str) -> None:
        req = VcsRequest("git", "https://x", ref, "")
        with pytest.raises(VcsCloneError, match=r"vcs\.require-pin"):
            _resolve_sha(req, require_pin=True)

    def test_floating_no_pin_calls_ls_remote(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sha = "1" * 40
        recorded = _record_git(monkeypatch, refs=f"{sha}\trefs/heads/main\n".encode())
        req = VcsRequest("git", "https://x", "main", "")

        assert _resolve_sha(req, require_pin=False) == sha
        assert len(recorded) == 1

    def test_floating_no_match_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _record_git(monkeypatch, refs=b"")
        req = VcsRequest("git", "https://x", "missing", "")

        with pytest.raises(VcsCloneError, match="no ref"):
            _resolve_sha(req, require_pin=False)

    def test_floating_invalid_sha_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _record_git(monkeypatch, refs=b"garbage\trefs/heads/main\n")
        req = VcsRequest("git", "https://x", "main", "")

        with pytest.raises(VcsCloneError, match="unexpected"):
            _resolve_sha(req, require_pin=False)

    def test_ls_remote_failure_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        missing = FileNotFoundError("git not on PATH")
        monkeypatch.setattr(subprocess, "run", Mock(side_effect=missing))
        req = VcsRequest("git", "https://x", "main", "")

        with pytest.raises(VcsCloneError):
            _resolve_sha(req, require_pin=False)

    def test_unusable_scratch_directory_raises(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A scratch directory nab cannot create surfaces as a clone error.

        The temporary root is a regular file, so ``mkdtemp`` raises
        ``NotADirectoryError`` before Git starts.
        """
        not_a_directory = tmp_path / "tmp"
        not_a_directory.write_text("")
        monkeypatch.setattr(tempfile, "tempdir", str(not_a_directory))

        req = VcsRequest("git", "https://x", "main", "")
        with pytest.raises(VcsCloneError):
            _resolve_sha(req, require_pin=False)


class TestResolveShaAnnotatedTag:
    """An annotated tag resolves to its commit, not the tag object.

    ``git ls-remote repo <ref>`` returns only the tag-object line for an
    exact ref; the peeled ``refs/tags/<ref>^{}`` commit line appears only
    when the peeled ref is queried too, so ``_resolve_sha`` must ask for
    it to pin the commit a ``git tag -a`` release points at.
    """

    def test_annotated_tag_resolves_to_commit_not_tag_object(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        tag_object = "a" * 40
        commit = "b" * 40
        listing = f"{tag_object}\trefs/tags/v1\n{commit}\trefs/tags/v1^{{}}\n"
        calls = _record_git(monkeypatch, refs=listing.encode())
        req = VcsRequest("git", "https://x", "v1", "")

        resolved = _resolve_sha(req, require_pin=False)

        assert resolved == commit
        (call,) = calls
        assert call.args[-2:] == ["v1", "v1^{}"]


class TestResolveShaNonUtf8Ref:
    """ls-remote output that is not valid UTF-8 raises a VcsCloneError.

    ``git ls-remote repo <ref>`` advertises every ref whose tail matches
    the pattern at a slash boundary, and ref names are byte strings, so an
    ordinary request can come back with a line naming some other ref.
    """

    def test_non_utf8_ref_name_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sibling = "a" * 40
        wanted = "b" * 40

        lines = [
            f"{sibling}\trefs/heads/".encode() + b"\xff/main",
            f"{wanted}\trefs/heads/main".encode(),
        ]
        _record_git(monkeypatch, refs=b"\n".join(lines) + b"\n")
        req = VcsRequest("git", "https://x", "main", "")

        with pytest.raises(VcsCloneError, match="not valid UTF-8"):
            _resolve_sha(req, require_pin=False)


class TestStalledRemote:
    """A remote that accepts the connection and then goes quiet must not hang."""

    @pytest.mark.parametrize("repo_url", _STALLED_REPO_URLS)
    def test_ls_remote_gives_up(
        self,
        repo_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(subprocess, "run", _stalled_remote)
        req = VcsRequest("git", repo_url, "main", "")
        with pytest.raises(VcsCloneError, match="ls-remote"):
            _resolve_sha(req, require_pin=False)

    @pytest.mark.parametrize("repo_url", _STALLED_REPO_URLS)
    def test_fetch_gives_up_and_rolls_back(
        self,
        repo_url: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(subprocess, "run", _stalled_remote)
        req = VcsRequest("git", repo_url, "a" * 40, "")
        with pytest.raises(VcsCloneError, match="failed to clone"):
            prepare_clone(tmp_path, req, require_pin=True)

        repo_dir = next((tmp_path / "vcs").iterdir())
        assert list(repo_dir.iterdir()) == []

    def test_fetch_bound_outlasts_a_quiet_pack_build(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A big repo sends nothing but keepalives while the server packs it."""
        calls = _record_git(monkeypatch)
        req = VcsRequest("git", "https://example.invalid/x/y.git", "a" * 40, "")

        prepare_clone(tmp_path, req, require_pin=True)

        (fetch,) = (call for call in calls if call.args[1] == "fetch")
        assert fetch.timeout is not None
        assert fetch.timeout >= 15 * 60


class TestPrepareClone:
    def test_idempotent_when_marked_complete(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        request = VcsRequest("git", "https://example/repo.git", "c" * 40, "")
        dest = _checkout_path(tmp_path, request)
        _mark_complete(dest)
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.path == dest
        assert clone.commit_sha == request.ref
        assert clone.subdirectory == ""

    def test_partial_clone_wiped_and_retried(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        request = VcsRequest("git", "https://example/repo.git", "d" * 40, "")
        dest = _checkout_path(tmp_path, request)
        dest.mkdir(parents=True)
        (dest / "garbage.txt").write_text("stale")
        calls = _record_git(monkeypatch)

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.path == dest
        assert clone.commit_sha == request.ref
        assert (dest / ".git").is_dir()
        assert not (dest / "garbage.txt").exists()
        assert [call.args[1] for call in calls] == ["init", "fetch", "checkout"]

    def test_failure_rolls_back(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def fail_fetch(_path: Path) -> NoReturn:
            raise subprocess.CalledProcessError(128, "git fetch")

        _record_git(monkeypatch, on_fetch=fail_fetch)
        request = VcsRequest("git", "https://example/repo.git", "e" * 40, "")

        with pytest.raises(VcsCloneError, match="failed to clone"):
            prepare_clone(tmp_path, request, require_pin=True)

        repository = _checkout_path(tmp_path, request).parent
        assert not list(repository.iterdir())

    def test_non_executable_git_fails_the_clone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Translate a permission failure from the Git executable."""

        denied = PermissionError(errno.EACCES, "Permission denied", "git")
        monkeypatch.setattr(subprocess, "run", Mock(side_effect=denied))
        req = VcsRequest("git", "https://example/repo.git", "a" * 40, "")

        with pytest.raises(VcsCloneError, match="Permission denied"):
            prepare_clone(tmp_path, req, require_pin=True)

    def test_interrupted_fetch_leaves_no_temp_clone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def interrupt_fetch(cwd: Path) -> NoReturn:
            (cwd / ".git" / "partial").touch()
            raise KeyboardInterrupt

        _record_git(monkeypatch, on_fetch=interrupt_fetch)
        request = VcsRequest("git", "https://example/repo.git", "f" * 40, "")

        with pytest.raises(KeyboardInterrupt):
            prepare_clone(tmp_path, request, require_pin=True)

        repository = _checkout_path(tmp_path, request).parent
        assert not list(repository.iterdir())

    def test_subdirectory_propagates(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        request = VcsRequest("git", "https://example/r.git", "f" * 40, "subpkg")
        _mark_complete(_checkout_path(tmp_path, request))
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.subdirectory == "subpkg"

    def test_init_only_tree_from_interrupted_fetch_is_recloned(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A Git directory alone does not prove that checkout finished."""
        request = VcsRequest("git", "https://example/repo.git", "d" * 40, "")
        dest = _checkout_path(tmp_path, request)
        (dest / ".git").mkdir(parents=True)
        _record_git(monkeypatch, project="[project]\n")

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.path == dest
        assert (dest / "pyproject.toml").is_file()

    def test_incomplete_clone_never_visible_at_cache_path(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Publish the tree only after fetch and checkout complete."""
        request = VcsRequest("git", "https://example/repo.git", "e" * 40, "")
        dest = _checkout_path(tmp_path, request)

        def check_unpublished(_path: Path) -> None:
            assert not dest.exists()

        calls = _record_git(
            monkeypatch, on_fetch=check_unpublished, project="[project]\n"
        )

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert [call.args[1] for call in calls].count("fetch") == 1
        assert clone.path == dest
        assert (dest / "pyproject.toml").is_file()

    def test_lost_publish_race_returns_winner_clone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Keep the clone that a concurrent run completed first."""
        request = VcsRequest("git", "https://example/repo.git", "f" * 40, "")
        dest = _checkout_path(tmp_path, request)

        def publish_winner(_path: Path) -> None:
            _mark_complete(dest)
            (dest / "pyproject.toml").write_text("winner")

        _record_git(monkeypatch, on_fetch=publish_winner, project="loser")

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.path == dest
        assert (dest / "pyproject.toml").read_text() == "winner"
        assert list(dest.parent.iterdir()) == [dest]

    def test_unmarked_tree_appearing_during_clone_raises(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A foreign unmarked tree blocks publication."""
        request = VcsRequest("git", "https://example/repo.git", "a" * 40, "")
        dest = _checkout_path(tmp_path, request)

        def publish_incomplete(_path: Path) -> None:
            (dest / ".git").mkdir(parents=True)

        _record_git(monkeypatch, on_fetch=publish_incomplete)

        with pytest.raises(VcsCloneError, match="could not be moved into place"):
            prepare_clone(tmp_path, request, require_pin=True)

        assert list(dest.parent.iterdir()) == [dest]

    def test_unreadable_winner_reports_a_clone_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request = VcsRequest("git", "https://example/repo.git", "a" * 40, "")
        dest = _checkout_path(tmp_path, request)
        refused = PermissionError("cannot read the completion marker")

        def publish_winner(_path: Path) -> None:
            _mark_complete(dest)

        def check_marker(path: Path) -> bool:
            if path.exists():
                raise refused

            return False

        _record_git(monkeypatch, on_fetch=publish_winner)
        monkeypatch.setattr("nab_index.vcs._checkout._clone_complete", check_marker)

        with pytest.raises(VcsCloneError, match="completion marker") as caught:
            prepare_clone(tmp_path, request, require_pin=True)

        assert caught.value.__cause__ is refused
        assert list(dest.parent.iterdir()) == [dest]

    @pytest.mark.parametrize("after_lookup", [1, 2], ids=["initial", "before-cleanup"])
    def test_reuses_a_checkout_published_during_lookup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_lookup: int
    ) -> None:
        request = VcsRequest("git", "https://example/repo.git", "b" * 40, "pkg")
        dest = _checkout_path(tmp_path, request)
        (dest / "partial").mkdir(parents=True)
        lookups = 0

        def publish_after_lookup(path: Path) -> bool:
            nonlocal lookups
            found = _clone_complete(path)
            lookups += 1
            if lookups == after_lookup:
                # A second process replaces the partial tree just after our read.
                dest.rename(tmp_path / "discarded")
                _mark_complete(dest)
                (dest / "content.txt").write_text("kept")

            return found

        monkeypatch.setattr(
            "nab_index.vcs._checkout._clone_complete", publish_after_lookup
        )
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.path == dest
        assert clone.commit_sha == request.ref
        assert clone.subdirectory == request.subdirectory
        assert (dest / "content.txt").read_text() == "kept"
        assert list(dest.parent.iterdir()) == [dest]

    @pytest.mark.parametrize("backend", ["git", "hg"])
    @pytest.mark.parametrize("after_move", [False, True], ids=["shared", "moved"])
    def test_unreadable_marker_preserves_the_checkout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        backend: str,
        *,
        after_move: bool,
    ) -> None:
        request = VcsRequest(backend, "https://example/repo", "a" * 40, "")
        dest = _checkout_path(tmp_path, request)
        marker = dest / f".{backend}" / _COMPLETE_MARKER
        marker.parent.mkdir(parents=True)
        marker.touch()
        stat = Path.stat
        refused = PermissionError("unreadable marker")

        def deny_marker(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
            if path.name == marker.name:
                # Simulate the marker appearing only after the last shared lookup.
                if after_move and path == marker:
                    raise FileNotFoundError

                raise refused

            return stat(path, follow_symlinks=follow_symlinks)

        monkeypatch.setattr(Path, "stat", deny_marker)
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        with pytest.raises(VcsCloneError) as caught:
            prepare_clone(tmp_path, request, require_pin=True)

        assert caught.value.__cause__ is refused
        assert list(marker.parent.iterdir()) == [marker]
        assert list(dest.parent.iterdir()) == [dest]

    def test_another_process_already_removed_the_partial_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request = VcsRequest("git", "https://example/repo", "d" * 40, "")
        dest = _checkout_path(tmp_path, request)
        dest.mkdir(parents=True)
        rename = Path.rename

        def remove_first(path: Path, target: Path) -> Path:
            if path == dest:
                dest.rmdir()

            return rename(path, target)

        monkeypatch.setattr(Path, "rename", remove_first)
        _record_git(monkeypatch)

        clone = prepare_clone(tmp_path, request, require_pin=True)

        assert clone.path == dest
        assert (dest / ".git" / _COMPLETE_MARKER).is_file()
        assert list(dest.parent.iterdir()) == [dest]

    def test_cleanup_leaves_a_file_in_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        request = VcsRequest("git", "https://example/repo", "e" * 40, "")
        dest = _checkout_path(tmp_path, request)
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"keep")

        # Simulate a file replacing a partial checkout after the marker check.
        monkeypatch.setattr(
            "nab_index.vcs._checkout._clone_complete", Mock(return_value=False)
        )
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        with pytest.raises(VcsCloneError, match="checkout directory"):
            prepare_clone(tmp_path, request, require_pin=True)

        assert dest.read_bytes() == b"keep"


def _deny_below(monkeypatch: pytest.MonkeyPatch, ancestor: Path) -> None:
    """Simulate a missing search bit below ``ancestor`` during lookup or creation."""
    original_stat, original_mkdir = Path.stat, Path.mkdir

    def refuse(path: Path) -> None:
        if ancestor in path.parents:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

    def denying_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        refuse(self)
        return original_stat(self, follow_symlinks=follow_symlinks)

    def denying_mkdir(
        self: Path, mode: int = 0o777, *, parents: bool = False, exist_ok: bool = False
    ) -> None:
        refuse(self)
        original_mkdir(self, mode, parents=parents, exist_ok=exist_ok)

    monkeypatch.setattr(Path, "stat", denying_stat)
    monkeypatch.setattr(Path, "mkdir", denying_mkdir)


class TestUnusableCacheEntry:
    """Reading or creating a clone's cache entry fails as VcsCloneError.

    The refusals are faked because chmod cannot produce them: the superuser
    ignores the mode bits, and Windows has none.
    """

    def test_unwritable_cache_root_reports_the_os_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A read-only cache root refuses the first directory nab makes under it."""
        vcs_dir = tmp_path / "vcs"
        original_mkdir = Path.mkdir

        def failing_mkdir(
            self: Path,
            mode: int = 0o777,
            *,
            parents: bool = False,
            exist_ok: bool = False,
        ) -> None:
            if self == vcs_dir:
                raise PermissionError(errno.EACCES, "Permission denied", str(self))

            original_mkdir(self, mode, parents=parents, exist_ok=exist_ok)

        monkeypatch.setattr(Path, "mkdir", failing_mkdir)
        req = VcsRequest("git", "https://example/repo.git", "a" * 40, "")

        with pytest.raises(VcsCloneError, match="is unusable") as excinfo:
            prepare_clone(tmp_path, req, require_pin=True)

        assert "Permission denied" in str(excinfo.value)

    def test_unsearchable_cache_ancestor_reports_the_os_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Nab reports a clone error when it cannot access the cache.

        The cache directory was made by another user, or sits under a home
        directory NFS squashes.
        """
        cache_root = tmp_path / "unsearchable" / "cache"
        (cache_root / "vcs").mkdir(parents=True)
        _deny_below(monkeypatch, tmp_path / "unsearchable")
        req = VcsRequest("git", "https://example/repo.git", "a" * 40, "")

        with pytest.raises(VcsCloneError, match="is unusable") as excinfo:
            prepare_clone(cache_root, req, require_pin=True)

        assert "Permission denied" in str(excinfo.value)

    def test_full_cache_filesystem_reports_the_os_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        failure = OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(tempfile, "mkdtemp", Mock(side_effect=failure))
        req = VcsRequest("git", "https://example/repo.git", "b" * 40, "")

        with pytest.raises(VcsCloneError, match="is unusable") as excinfo:
            prepare_clone(tmp_path, req, require_pin=True)

        assert "No space left on device" in str(excinfo.value)

    def test_unremovable_partial_clone_reports_the_os_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The pre-clone wipe's own refusal is reported, and nothing clones over it."""
        request = VcsRequest("git", "https://example/repo.git", "c" * 40, "")
        dest = _checkout_path(tmp_path, request)
        (dest / "objects").mkdir(parents=True)

        def failing_rmtree(
            path: Path, *, ignore_errors: bool = False, **_kwargs: object
        ) -> None:
            """Refuse the wipe, but honour ignore_errors so a silenced wipe shows."""
            if ignore_errors:
                return
            raise PermissionError(errno.EACCES, "Permission denied", str(path))

        monkeypatch.setattr(shutil, "rmtree", failing_rmtree)
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        with pytest.raises(VcsCloneError, match="is unusable") as excinfo:
            prepare_clone(tmp_path, request, require_pin=True)

        assert "Permission denied" in str(excinfo.value)


_EXPECTED_SCRUBBED_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_NAMESPACE",
)


class TestCacheLayout:
    """The clone cache key, and the git commands that fill an entry."""

    def _clone(
        self,
        cache_root: Path,
        requirement_url: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[Path, list[list[str]]]:
        """Record the Git arguments used to create the cached tree."""
        calls = _record_git(monkeypatch)
        clone = prepare_clone(
            cache_root,
            VcsRequest.parse(requirement_url),
            require_pin=True,
        )
        return clone.path, [call.args for call in calls]

    def test_offline_clone_reuses_a_commit_with_uppercase_hex(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sha = "a1" * 20
        repo = "git+https://example.com/pkg.git"
        cached, _ = self._clone(tmp_path, f"{repo}@{sha}", monkeypatch)
        requested = VcsRequest.parse(f"{repo}@{sha.upper()}")
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        clone = prepare_clone(tmp_path, requested, require_pin=True, offline=True)

        assert clone.path == cached
        assert clone.commit_sha == sha

    def test_repo_key_covers_the_repo_url_alone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The ``git+`` prefix, the ``@<sha>`` ref and the fragment are not keyed."""
        sha = "a" * 40
        path, _ = self._clone(
            tmp_path,
            f"git+https://example.com/repo.git@{sha}#subdirectory=pkg",
            monkeypatch,
        )

        # 3f71ca0a9a455fa9 is sha256("https://example.com/repo.git")[:16].
        assert path == tmp_path / "vcs" / "3f71ca0a9a455fa9" / sha

    def test_distinct_repo_urls_get_separate_cache_entries(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The repository suffix and trailing slash are part of the cache key."""
        sha = "b" * 40
        urls = (
            "https://example.com/repo.git",
            "https://example.com/repo",
            "https://example.com/repo.git/",
        )
        trees = [
            self._clone(tmp_path, f"git+{url}@{sha}", monkeypatch)[0] for url in urls
        ]

        assert len({tree.parent for tree in trees}) == len(urls)

    def test_entry_is_filled_by_init_fetch_checkout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sha = "c" * 40
        url = "https://example.com/repo.git"
        _, argv = self._clone(tmp_path, f"git+{url}@{sha}", monkeypatch)

        assert argv == [
            ["git", "init", "--quiet"],
            ["git", "fetch", "--quiet", "--depth", "1", url, sha],
            ["git", "checkout", "--quiet", "FETCH_HEAD"],
        ]


class TestAmbientGitEnvironment:
    """git's repo-selection variables must not reach nab's git calls."""

    def _set_ambient_vars(self, monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
        """Seed the environment a git call would inherit from the caller."""
        for name in _REPO_SELECTION_VARS:
            monkeypatch.setenv(name, str(home / name.lower()))
        monkeypatch.setenv("GIT_SSH_COMMAND", "ssh -i /keys/id_ed25519")

        # nab only defaults these, so an ambient value would hide the default.
        monkeypatch.delenv("GIT_CONFIG_GLOBAL", raising=False)
        monkeypatch.delenv("GIT_CONFIG_SYSTEM", raising=False)

    def _run_ls_remote(
        self,
        monkeypatch: pytest.MonkeyPatch,
        sha: str,
    ) -> list[dict[str, str]]:
        """Return the environment of each Git invocation during ref lookup."""
        calls = _record_git(monkeypatch, refs=f"{sha}\trefs/heads/main\n".encode())
        req = VcsRequest("git", "https://example/repo.git", "main", "")

        assert _resolve_sha(req, require_pin=False) == sha
        return [call.git_env for call in calls]

    def _assert_scrubbed(self, env: dict[str, str]) -> None:
        """Assert one env dropped the repo-selection vars and kept nab's own."""
        assert [name for name in _REPO_SELECTION_VARS if name in env] == []

        # The scrub stays narrow: git+ssh reaches credentials through this one.
        assert env["GIT_SSH_COMMAND"] == "ssh -i /keys/id_ed25519"

        assert env["GIT_TERMINAL_PROMPT"] == "0"
        assert env["GIT_CONFIG_GLOBAL"] == "/dev/null"
        assert env["GIT_CONFIG_SYSTEM"] == "/dev/null"

    def test_scrubbed_vars_are_pinned(self) -> None:
        """The other tests read the production tuple, so nothing else sees it change."""
        assert _REPO_SELECTION_VARS == _EXPECTED_SCRUBBED_VARS

    def test_clone_drops_inherited_repo_selection_vars(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_ambient_vars(monkeypatch, tmp_path / "elsewhere")
        sha = "a" * 40
        calls = _record_git(monkeypatch)
        req = VcsRequest("git", "https://example/repo.git", sha, "")

        prepare_clone(tmp_path, req, require_pin=True)

        assert len(calls) == 3
        for call in calls:
            self._assert_scrubbed(call.git_env)

    def test_ls_remote_drops_inherited_repo_selection_vars(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        self._set_ambient_vars(monkeypatch, tmp_path / "elsewhere")
        seen = self._run_ls_remote(monkeypatch, "b" * 40)

        assert len(seen) == 1
        self._assert_scrubbed(seen[0])

    def test_ls_remote_keeps_ambient_git_config_paths(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """nab defaults the config paths, so a caller's own values survive."""
        self._set_ambient_vars(monkeypatch, tmp_path / "elsewhere")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/some/path")
        monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/other/path")

        seen = self._run_ls_remote(monkeypatch, "d" * 40)

        assert seen[0]["GIT_CONFIG_GLOBAL"] == "/some/path"
        assert seen[0]["GIT_CONFIG_SYSTEM"] == "/other/path"

    def test_marker_write_failure_does_not_blame_the_remote(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Report a failed local marker write as a cache failure."""
        sha = "c" * 40

        _record_git(monkeypatch)
        failure = OSError(errno.ENOSPC, "No space left on device")
        monkeypatch.setattr(Path, "touch", Mock(side_effect=failure))
        req = VcsRequest("git", "https://example/repo.git", sha, "")

        with pytest.raises(VcsCloneError) as caught:
            prepare_clone(tmp_path, req, require_pin=True)

        assert caught.value.__cause__ is failure
        message = str(caught.value)
        assert "could not be marked complete" in message
        assert "failed to clone" not in message
        assert list((tmp_path / "vcs").rglob("*.tmp")) == []


class TestAmbientGitRepository:
    """A checkout nab is invoked from must not configure nab's git calls."""

    def _run_git(self, args: list[str], cwd: Path) -> str:
        """Run git with ``args`` in ``cwd`` and return its stripped stdout."""
        git = shutil.which("git")
        assert git is not None
        proc = subprocess.run(  # noqa: S603 - git is a runtime dep
            [git, *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        )
        return proc.stdout.strip()

    def _commit_repo(self, path: Path, content: str) -> str:
        """Create a one-commit repo on ``main`` at ``path``, returning its SHA."""
        path.mkdir()
        self._run_git(["init", "--quiet", "-b", "main"], path)
        (path / "f.txt").write_text(content)
        self._run_git(["add", "f.txt"], path)
        self._run_git(
            [
                "-c",
                "user.name=nab tests",
                "-c",
                "user.email=tests@example.invalid",
                "commit",
                "--quiet",
                "--no-gpg-sign",
                "-m",
                content,
            ],
            path,
        )
        return self._run_git(["rev-parse", "HEAD"], path)

    def _rewriting_checkout(self, tmp_path: Path) -> tuple[Path, str, str]:
        """Build an origin, a diverged mirror, and a checkout that swaps them.

        The checkout's local config rewrites the origin's URL to the
        mirror's, so any git command that reads that config answers from
        the wrong repository.  Returns the checkout, the origin's URL,
        and the SHA the origin's ``main`` names.
        """
        origin_sha = self._commit_repo(tmp_path / "origin", "origin")
        mirror_sha = self._commit_repo(tmp_path / "mirror", "mirror")
        assert origin_sha != mirror_sha

        origin_url = (tmp_path / "origin").as_uri()
        mirror_url = (tmp_path / "mirror").as_uri()

        work = tmp_path / "work"
        work.mkdir()
        self._run_git(["init", "--quiet"], work)
        self._run_git(
            ["config", "--local", f"url.{mirror_url}.insteadOf", origin_url],
            work,
        )
        return work, origin_url, origin_sha

    def test_ls_remote_ignores_a_rewrite_in_the_invoking_checkout(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The rewrite in the current directory's checkout does not apply."""
        work, origin_url, origin_sha = self._rewriting_checkout(tmp_path)
        monkeypatch.chdir(work)

        req = VcsRequest("git", origin_url, "main", "")

        assert _resolve_sha(req, require_pin=False) == origin_sha

    def test_ls_remote_ignores_a_rewrite_around_the_temporary_directory(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A scratch directory inside the checkout does not expose the rewrite."""
        work, origin_url, origin_sha = self._rewriting_checkout(tmp_path)
        scratch_root = work / "tmp"
        scratch_root.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch_root))
        monkeypatch.chdir(work)

        req = VcsRequest("git", origin_url, "main", "")

        assert _resolve_sha(req, require_pin=False) == origin_sha


class TestOfflineClone:
    """``offline`` withholds every git call that would reach the remote."""

    def test_cold_cache_fails_without_touching_the_remote(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(subprocess, "run", _refuse_git)
        req = VcsRequest("git", "https://example.com/repo.git", "a" * 40, "")
        with pytest.raises(VcsCloneError, match="offline"):
            prepare_clone(tmp_path, req, require_pin=True, offline=True)

    def test_warm_cache_is_served(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        request = VcsRequest("git", "https://example.com/repo.git", "b" * 40, "")
        dest = _checkout_path(tmp_path, request)
        _mark_complete(dest)
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        clone = prepare_clone(tmp_path, request, require_pin=True, offline=True)

        assert clone.path == dest
        assert clone.commit_sha == request.ref

    def test_floating_ref_is_not_resolved(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A cached commit does not allow an offline branch lookup."""
        request = VcsRequest("git", "https://example.com/repo.git", "main", "")
        _mark_complete(_checkout_path(tmp_path, request, "c" * 40))
        monkeypatch.setattr(subprocess, "run", _refuse_git)

        with pytest.raises(VcsCloneError, match="offline"):
            prepare_clone(tmp_path, request, require_pin=False, offline=True)

    @pytest.mark.parametrize("with_host", [False, True], ids=["local", "host"])
    def test_file_url_still_clones(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_host: bool
    ) -> None:
        """Git reads both file URLs through the filesystem, including UNC paths."""
        repo = (
            "file://server/share/repo.git"
            if with_host
            else (tmp_path / "repo").as_uri()
        )
        request = VcsRequest("git", repo, "f" * 40, "")
        calls = _record_git(monkeypatch)

        clone = prepare_clone(tmp_path, request, require_pin=True, offline=True)

        assert clone.commit_sha == request.ref
        assert [call.args[1] for call in calls] == ["init", "fetch", "checkout"]

    def test_file_url_floating_ref_still_resolves(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        sha = "e" * 40
        request = VcsRequest("git", (tmp_path / "repo").as_uri(), "main", "")
        _mark_complete(_checkout_path(tmp_path, request, sha))
        calls = _record_git(monkeypatch, refs=f"{sha}\trefs/heads/main\n".encode())

        clone = prepare_clone(tmp_path, request, require_pin=False, offline=True)

        assert clone.commit_sha == sha
        assert len(calls) == 1
