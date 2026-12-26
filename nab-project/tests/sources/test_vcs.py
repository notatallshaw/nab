"""Resolve, lock and build projects with VCS sources."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import DEFAULT, Mock, patch

import pytest
from packaging.requirements import Requirement
from packaging.version import Version

from nab_index import vcs
from nab_index.http.httpx import HttpxAsyncTransport
from nab_project import build_backend, resolve
from nab_project._resolve.cache import resolve_cache_scope
from nab_project.fetch.coordinator import FetchCoordinator
from nab_project.inputs import ResolveInputs
from nab_project.lockfile.builder import build_target_lock
from nab_project.lockfile.model import VcsPin
from nab_provider.metadata import WheelMetadata
from nab_provider.provider import (
    BuildPolicy,
    Provider,
    SourceNameMismatchError,
    UnsupportedSdistError,
)
from nab_provider.sources.model import LocalSource, VcsSource
from nab_provider.sources.vcs_admission import VcsConfig, VcsPolicy
from nab_provider.sources.vcs_request import VcsClone, VcsCloneError, VcsRequest
from nab_provider.targets.model import ResolveTarget
from nab_test_support.coordinator import make_coordinator

from ..vcs_fixtures import cached_git_checkout

_GIT_REPO = "https://example.com/foo.git"
_PIN = "a" * 40
_ALLOW_GIT = VcsConfig(
    policy=VcsPolicy.ALLOW,
    allowed_schemes=frozenset({"git+https"}),
    allowed_repos=("https://example.com/",),
    require_pin=True,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from nab_index.http.transport import AsyncHttpTransport
    from nab_provider.fetch_port import FetchPort


def _git_provider(
    cache: Path | None,
    *,
    port: FetchPort | None = None,
    build_policy: BuildPolicy = BuildPolicy.NEVER,
    subdirectory: str = "",
) -> Provider:
    url = f"git+{_GIT_REPO}@{_PIN}"
    if subdirectory:
        url += f"#subdirectory={subdirectory}"

    return Provider(
        make_coordinator() if port is None else port,
        vcs_config=_ALLOW_GIT,
        vcs_sources=[VcsSource(name="foo", url=url)],
        vcs_cache_dir=cache,
        build_policy=build_policy,
    )


def _refuse_git(args: list[str], **_kwargs: object) -> object:
    if args[0] == "git":
        msg = "cached and offline sources must not invoke git"
        raise AssertionError(msg)

    # The build interpreter still needs to run.
    return DEFAULT


@pytest.fixture(autouse=True)
def _guard_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        subprocess, "run", Mock(wraps=subprocess.run, side_effect=_refuse_git)
    )


class TestProviderVcsIntegration:
    def test_declared_source_is_not_cloned_offline(self, tmp_path: Path) -> None:
        with FetchCoordinator(transport=HttpxAsyncTransport(), offline=True) as port:
            provider = _git_provider(tmp_path / "cache", port=port)

            with pytest.raises(UnsupportedSdistError, match="offline"):
                provider.fetch_versions("foo")

    def test_pinned_clone_resolves(self, tmp_path: Path) -> None:
        """Read a pinned revision from the existing checkout."""
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, _PIN)
        (clone_dir / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )

        provider = _git_provider(tmp_path / "cache")
        versions = provider.fetch_versions("foo")

        assert len(versions) == 1
        assert str(versions[0][0]) == "1.0.0"
        assert provider.vcs_pin_for("foo") == _PIN
        assert provider.vcs_pin_for("missing") is None

    def test_relative_cache_dir_yields_an_absolute_clone_uri(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A relative cache path must still yield an absolute file URI."""
        monkeypatch.chdir(tmp_path)
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, _PIN)
        (clone_dir / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )

        provider = _git_provider(Path("cache"))
        versions = provider.fetch_versions("foo")

        assert len(versions) == 1
        assert versions[0][1].url == clone_dir.resolve().as_uri()

    def test_mercurial_pin_uses_the_verified_node_and_subdirectory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        node = "a" * 40
        cache = tmp_path / "cache"
        checkout = cache / "checkout"
        project = checkout / "packages" / "foo"
        project.mkdir(parents=True)
        (project / "pyproject.toml").write_text(
            '[project]\nname="foo"\nversion="1.0.0"\n', encoding="utf-8"
        )
        repo = "https://example.com/foo"

        def prepare_clone(
            cache_root: Path, request: VcsRequest, *, require_pin: bool, offline: bool
        ) -> VcsClone:
            assert cache_root == cache
            assert require_pin
            assert not offline
            assert request == VcsRequest("hg", repo, node.upper(), "packages/foo")
            return VcsClone(checkout, node, request.subdirectory)

        monkeypatch.setattr(vcs, "prepare_clone", prepare_clone)
        provider = Provider(
            make_coordinator(),
            vcs_sources=[
                VcsSource(
                    name="foo",
                    url=f"hg+{repo}@{node.upper()}#subdirectory=packages/foo",
                ),
            ],
            vcs_cache_dir=cache,
            build_policy=BuildPolicy.NEVER,
        )

        provider.fetch_versions("foo")
        lock = build_target_lock(
            provider, ResolveTarget.for_host(), {"foo": Version("1.0.0")}
        )

        pin = lock.pins["foo"]
        assert isinstance(pin, VcsPin)
        assert pin.vcs_type == "hg"
        assert pin.commit_id == node
        assert pin.requested_revision is None
        assert pin.subdirectory == "packages/foo"
        assert pin.repo_url == f"hg+{repo}@{node}#subdirectory=packages/foo"

    @pytest.mark.parametrize("outside", [False, True])
    def test_vcs_source_subdirectory_is_checked_before_reading_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, outside: bool
    ) -> None:
        node = "a" * 40
        root = tmp_path.resolve() / "checkout"
        root.mkdir()
        message = "cannot resolve the source subdirectory"
        if outside:
            target = root.parent / "other"
            target.mkdir()
            (target / "pyproject.toml").write_text(
                '[project]\nname="foo"\nversion="1"\n', encoding="utf-8"
            )
            link = root / "package"
            try:
                link.symlink_to(target, target_is_directory=True)
            except OSError:
                original_resolve = Path.resolve

                def resolve(path: Path, *, strict: bool = False) -> Path:
                    if path == link:
                        return target
                    return original_resolve(path, strict=strict)

                monkeypatch.setattr(Path, "resolve", resolve)
            message = "source subdirectory leaves the checkout"

        monkeypatch.setattr(
            vcs, "prepare_clone", Mock(return_value=VcsClone(root, node, "package"))
        )
        provider = Provider(
            make_coordinator(),
            vcs_config=VcsConfig(
                policy=VcsPolicy.ALLOW,
                allowed_schemes=frozenset({"git+https"}),
                allowed_repos=("https://example.com/foo",),
            ),
            vcs_sources=[
                VcsSource(
                    name="foo",
                    url=f"git+https://example.com/foo@{node}#subdirectory=package",
                )
            ],
            vcs_cache_dir=tmp_path / "cache",
            build_policy=BuildPolicy.NEVER,
        )

        with pytest.raises(UnsupportedSdistError, match=message):
            provider.fetch_versions("foo")

    def test_floating_ref_lock_records_resolved_sha(self, tmp_path: Path) -> None:
        """Keep the branch name separate from the immutable commit in the lock."""
        sha = "b" * 40
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, sha)
        (clone_dir / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0.0"\n',
            encoding="utf-8",
        )

        remote = subprocess.CompletedProcess(
            ["git", "ls-remote"], 0, stdout=f"{sha}\trefs/heads/main\n".encode()
        )
        provider = Provider(
            make_coordinator(),
            vcs_config=VcsConfig(
                policy=VcsPolicy.ALLOW,
                allowed_schemes=frozenset({"git+https"}),
                allowed_repos=("https://example.com/",),
                require_pin=False,
            ),
            vcs_sources=[
                VcsSource(name="foo", url="git+https://example.com/foo.git@main"),
            ],
            vcs_cache_dir=tmp_path / "cache",
            build_policy=BuildPolicy.NEVER,
        )

        with patch.object(subprocess, "run", return_value=remote) as run:
            provider.fetch_versions("foo")

        run.assert_called_once()
        assert run.call_args.args[0][:3] == ["git", "ls-remote", _GIT_REPO]

        lock = build_target_lock(
            provider, ResolveTarget.for_host(), {"foo": Version("1.0.0")}
        )

        pin = lock.pins["foo"]
        assert isinstance(pin, VcsPin)
        assert pin.commit_id == sha
        assert pin.requested_revision == "main"

    def test_name_mismatch_refused(self, tmp_path: Path) -> None:
        """A cloned repo whose [project].name differs from the source name aborts."""
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, _PIN)
        (clone_dir / "pyproject.toml").write_text(
            '[project]\nname = "bar"\nversion = "9.9.9"\n'
            'dependencies = ["unrelated-dep==6.6.6"]\n',
            encoding="utf-8",
        )

        provider = _git_provider(tmp_path / "cache")

        with pytest.raises(SourceNameMismatchError, match="bar") as excinfo:
            provider.fetch_versions("foo")

        assert "foo" in str(excinfo.value)

    def test_vcs_under_block_policy_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="current policy is block"):
            Provider(
                make_coordinator(),
                vcs_config=VcsConfig(policy=VcsPolicy.BLOCK),
                vcs_sources=[
                    VcsSource(name="foo", url="git+https://example.com/foo.git@abc"),
                ],
                vcs_cache_dir=tmp_path / "cache",
                build_policy=BuildPolicy.NEVER,
            )

    def test_vcs_without_cache_dir_raises(self) -> None:
        provider = _git_provider(None)

        with pytest.raises(UnsupportedSdistError, match=r"no.*vcs_cache_dir"):
            provider.fetch_versions("foo")

    def test_clone_error_surfaces_as_unsupported_sdist(self, tmp_path: Path) -> None:
        failure = VcsCloneError("simulated clone failure")
        provider = _git_provider(tmp_path / "cache")

        with (
            patch.object(vcs, "prepare_clone", autospec=True, side_effect=failure),
            pytest.raises(UnsupportedSdistError, match="simulated") as caught,
        ):
            provider.fetch_versions("foo")

        assert caught.value.__cause__ is failure

    def test_vcs_dynamic_deps_under_build_local_raises(self, tmp_path: Path) -> None:
        """Warming the cache cannot authorize a remote build under BUILD_LOCAL."""
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, _PIN)
        (clone_dir / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0"\ndynamic = ["dependencies"]\n',
            encoding="utf-8",
        )

        built = WheelMetadata(name="foo", version=Version("1.0"), requires_python=None)
        cache = tmp_path / "cache"

        with (
            resolve_cache_scope(None),
            patch.object(
                build_backend, "extract_metadata", autospec=True, return_value=built
            ) as backend,
        ):
            remote = _git_provider(cache, build_policy=BuildPolicy.BUILD_REMOTE)
            remote.fetch_versions("foo")

            local = _git_provider(cache, build_policy=BuildPolicy.BUILD_LOCAL)
            with pytest.raises(
                UnsupportedSdistError, match="build-policy 'build-remote'"
            ):
                local.fetch_versions("foo")

        backend.assert_called_once()

    def test_warm_clone_build_refused_under_an_offline_coordinator(
        self, tmp_path: Path
    ) -> None:
        """A cached checkout still needs the backend dependencies offline."""
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, _PIN)
        (clone_dir / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0"\ndynamic = ["dependencies"]\n'
            '\n[build-system]\nrequires = ["hatchling"]\n'
            'build-backend = "hatchling.build"\n',
            encoding="utf-8",
        )

        provider = _git_provider(
            tmp_path / "cache",
            port=make_coordinator(build_config=ResolveInputs(), offline=True),
            build_policy=BuildPolicy.BUILD_REMOTE,
        )

        with (
            patch.object(
                resolve,
                "resolve_for_targets",
                side_effect=AssertionError("unexpected network resolution"),
            ) as fetch,
            pytest.raises(
                UnsupportedSdistError,
                match="build requirements unavailable in offline mode: hatchling",
            ),
        ):
            provider.fetch_versions("foo")

        fetch.assert_not_called()

    def test_dynamic_backend_mutation_does_not_poison_cached_clone(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        clone_dir = cached_git_checkout(tmp_path / "cache", _GIT_REPO, _PIN)
        project = clone_dir / "pkg"
        project.mkdir()
        (project / "pyproject.toml").write_text(
            '[project]\nname = "foo"\nversion = "1.0.0"\ndynamic = ["dependencies"]\n',
            encoding="utf-8",
        )
        dependency = project / "dependency.txt"
        dependency.write_text("dep-one==1", encoding="utf-8")
        (clone_dir / "shared.txt").write_text("parent context", encoding="utf-8")

        def mutating_backend(
            path: Path,
            *,
            config: ResolveInputs | None,
            offline: bool,
            transport_factory: Callable[[], AsyncHttpTransport] | None,
        ) -> WheelMetadata:
            assert path.parent.name == clone_dir.name
            assert (path.parent / "shared.txt").read_text(encoding="utf-8") == (
                "parent context"
            )
            assert (path.parent / ".git").is_dir()
            backend_input = path / "dependency.txt"
            requires_dist = [Requirement(backend_input.read_text(encoding="utf-8"))]
            backend_input.write_text("dep-two==2", encoding="utf-8")
            return WheelMetadata(
                name="foo",
                version=Version("1.0.0"),
                requires_python=None,
                requires_dist=requires_dist,
                provides_extra=[],
            )

        monkeypatch.setattr(build_backend, "extract_metadata", mutating_backend)

        for _ in range(2):
            provider = _git_provider(
                tmp_path / "cache",
                build_policy=BuildPolicy.BUILD_REMOTE,
                subdirectory="pkg",
            )
            provider.fetch_versions("foo")

            metadata = provider.metadata_cache["foo", Version("1.0.0")]
            assert str(metadata.requires_dist[0]) == "dep-one==1"

        assert dependency.read_text(encoding="utf-8") == "dep-one==1"

    def test_duplicate_source_across_local_vcs_raises(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="duplicate source"):
            Provider(
                make_coordinator(),
                local_sources=[LocalSource("foo", str(tmp_path))],
                vcs_config=_ALLOW_GIT,
                vcs_sources=[VcsSource(name="foo", url=f"git+{_GIT_REPO}@{_PIN}")],
                vcs_cache_dir=tmp_path / "cache",
                build_policy=BuildPolicy.NEVER,
            )
