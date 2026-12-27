"""Tests for nab_project.download (resolver-driven artefact downloads)."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path

import pytest

from nab_index.cache import BuildWheelCache
from nab_project._compat import override
from nab_project.download import (
    DownloadEntry,
    DownloadError,
    DownloadResult,
    download_lock,
    iter_artifacts,
)
from nab_project.lockfile.model import (
    ArchivePin,
    IndexPin,
    LocalPin,
    LockInput,
    PinShape,
    SdistArtifact,
    TargetLock,
    VcsPin,
    WheelArtifact,
)
from nab_provider.errors import HttpError
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.tags import PlatformSpec

from ..lock_artifacts import make_sdist_artifact, make_wheel_artifact


def _target(
    python_version: str = "3.11", platform: str = "linux_x86_64"
) -> ResolveTarget:
    """One declared (python, platform) target of a resolve."""
    return ResolveTarget.for_declared(
        python_version=python_version, spec=PlatformSpec(platform)
    )


# A resolve always runs against at least one target, so one entry is the
# smallest lock there is.
_HOST = _target()


def _one(pins: Mapping[str, PinShape]) -> dict[str, TargetLock]:
    """Return the one-target map a single-environment resolve produces."""
    return {_HOST.label: TargetLock(target=_HOST, pins=dict(pins))}


def _targets(
    *entries: tuple[ResolveTarget, Mapping[str, PinShape]],
) -> dict[str, TargetLock]:
    """Return the per-target map for the given ``(target, pins)`` pairs."""
    return {
        target.label: TargetLock(target=target, pins=dict(pins))
        for target, pins in entries
    }


def _index_pin(
    name: str = "foo",
    version: str = "1.0",
    *,
    sdist_sha: str | None = None,
    wheel_sha: str | None = None,
) -> IndexPin:
    sdist = (
        make_sdist_artifact(name, version, sha256=sdist_sha, size=4)
        if sdist_sha
        else None
    )
    wheels = ()
    if wheel_sha is not None:
        wheels = (
            make_wheel_artifact(
                name,
                version,
                sha256=wheel_sha,
                size=4,
                url=f"https://example.com/{name}-{version}.whl",
            ),
        )
    return IndexPin(
        name=name,
        version=version,
        index="pypi",
        sdist=sdist,
        wheels=wheels,
    )


@dataclass
class _FakeResponse:
    content: bytes
    status_code: int = 200
    url: str = "https://example.com/"

    @property
    def headers(self) -> Mapping[str, str]:
        return {}

    @property
    def text(self) -> str:
        return self.content.decode()

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            msg = f"HTTP {self.status_code}"
            raise HttpError(msg)


class _FakeTransport:
    def __init__(self, responses: dict[str, bytes], *, status_code: int = 200) -> None:
        self._responses = responses
        self._status_code = status_code
        self.requested: list[str] = []
        self.closed = False
        self.close_calls = 0

    async def get(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> _FakeResponse:
        del headers
        self.requested.append(url)
        return _FakeResponse(
            content=self._responses[url], status_code=self._status_code, url=url
        )

    async def aclose(self) -> None:
        self.close_calls += 1
        self.closed = True


class TestIterArtifacts:
    def test_index_pin_yields_sdist_and_wheels(self) -> None:
        pin = _index_pin(sdist_sha="b" * 64, wheel_sha="a" * 64)
        entries = list(iter_artifacts(LockInput(targets=_one({"foo": pin}))))
        assert [e.filename for e in entries] == [
            "foo-1.0.tar.gz",
            "foo-1.0-py3-none-any.whl",
        ]

    def test_local_pin_skipped(self, tmp_path: Path) -> None:
        entries = list(
            iter_artifacts(
                LockInput(
                    targets=_one(
                        {"foo": LocalPin(name="foo", version="1.0", path=str(tmp_path))}
                    )
                )
            )
        )
        assert entries == []

    def test_vcs_pin_skipped(self) -> None:
        entries = list(
            iter_artifacts(
                LockInput(
                    targets=_one(
                        {
                            "foo": VcsPin(
                                name="foo",
                                version="1.0",
                                repo_url="git+https://x/y.git",
                                bare_repo_url="https://x/y.git",
                                commit_id="a" * 40,
                            ),
                        }
                    )
                )
            )
        )
        assert entries == []

    def test_index_pin_without_artefacts(self) -> None:
        pin = _index_pin()
        entries = list(iter_artifacts(LockInput(targets=_one({"foo": pin}))))
        assert entries == []

    def test_universal_unions_every_target(self) -> None:
        linux = _index_pin(name="foo", version="1.0", wheel_sha="a" * 64)
        windows = _index_pin(name="bar", version="2.0", wheel_sha="b" * 64)
        lock = LockInput(
            targets=_targets(
                (_target("3.12", "linux_x86_64"), {"foo": linux}),
                (_target("3.12", "windows_amd64"), {"bar": windows}),
            )
        )
        assert sorted(e.filename for e in iter_artifacts(lock)) == [
            "bar-2.0-py3-none-any.whl",
            "foo-1.0-py3-none-any.whl",
        ]

    def test_universal_dedups_shared_artefact_by_url(self) -> None:
        shared = _index_pin(name="foo", version="1.0", wheel_sha="a" * 64)
        lock = LockInput(
            targets=_targets(
                (_target("3.12", "linux_x86_64"), {"foo": shared}),
                (_target("3.12", "windows_amd64"), {"foo": shared}),
            )
        )
        assert [e.filename for e in iter_artifacts(lock)] == [
            "foo-1.0-py3-none-any.whl"
        ]

    def test_universal_skips_local_and_vcs_pins(self, tmp_path: Path) -> None:
        lock = LockInput(
            targets=_targets(
                (
                    _target("3.12", "linux_x86_64"),
                    {
                        "loc": LocalPin(name="loc", version="1.0", path=str(tmp_path)),
                        "vcs": VcsPin(
                            name="vcs",
                            version="1.0",
                            repo_url="git+https://x/y.git",
                            bare_repo_url="https://x/y.git",
                            commit_id="a" * 40,
                        ),
                        "idx": _index_pin(
                            name="idx", version="1.0", wheel_sha="c" * 64
                        ),
                    },
                )
            )
        )
        assert [e.filename for e in iter_artifacts(lock)] == [
            "idx-1.0-py3-none-any.whl"
        ]


class TestDownloadLock:
    def test_writes_files_and_verifies_hashes(self, tmp_path: Path) -> None:
        wheel_bytes = b"WHEELDATA"
        sdist_bytes = b"SDISTDATA"
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
        sdist_sha = hashlib.sha256(sdist_bytes).hexdigest()
        pin = _index_pin(sdist_sha=sdist_sha, wheel_sha=wheel_sha)
        transport = _FakeTransport(
            {
                "https://example.com/foo-1.0.tar.gz": sdist_bytes,
                "https://example.com/foo-1.0.whl": wheel_bytes,
            }
        )
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            tmp_path,
        )
        assert isinstance(result, DownloadResult)
        assert sorted(p.name for p in result.written) == [
            "foo-1.0-py3-none-any.whl",
            "foo-1.0.tar.gz",
        ]
        assert (tmp_path / "foo-1.0.tar.gz").read_bytes() == sdist_bytes

        assert transport.closed
        assert transport.close_calls == 1

    @pytest.mark.parametrize("limit", [0, -1])
    def test_nonpositive_concurrency_closes_transport(
        self, tmp_path: Path, limit: int
    ) -> None:
        transport = _FakeTransport({})
        output = tmp_path / "wheels"
        with pytest.raises(ValueError, match="max_concurrency"):
            download_lock(
                LockInput(targets=_one({})), transport, output, max_concurrency=limit
            )

        assert transport.close_calls == 1
        assert transport.requested == []
        assert not output.exists()

    @pytest.mark.parametrize("child", ["", "wheels"], ids=["output", "parent"])
    def test_output_directory_failure_closes_transport(
        self, tmp_path: Path, child: str
    ) -> None:
        obstruction = tmp_path / "existing-file"
        obstruction.write_bytes(b"preserve me")
        output = obstruction / child
        transport = _FakeTransport({})

        with pytest.raises(OSError, match="existing-file") as excinfo:
            download_lock(LockInput(targets=_one({})), transport, output)

        assert excinfo.value.filename in (str(obstruction), str(output))
        assert obstruction.read_bytes() == b"preserve me"

        assert transport.requested == []
        assert transport.closed
        assert transport.close_calls == 1

    @pytest.mark.parametrize(
        "pin",
        [
            IndexPin(
                name="foo",
                version="1.0",
                index="https://example.com/simple/",
                wheels=(
                    WheelArtifact(
                        filename="foo-1.0-py3-none-any.whl",
                        url="https://example.com/foo-1.0-py3-none-any.whl",
                        hashes=(),
                    ),
                ),
            ),
            IndexPin(
                name="foo",
                version="1.0",
                index="https://example.com/simple/",
                sdist=SdistArtifact(
                    filename="foo-1.0.tar.gz",
                    url="https://example.com/foo-1.0.tar.gz",
                    hashes=(("blake2b", "a" * 128),),
                ),
            ),
            ArchivePin(
                name="foo",
                version="1.0",
                url="https://example.com/foo-1.0.tar.gz",
                hashes=(),
            ),
        ],
        ids=["wheel", "sdist-unsupported-algorithm", "archive"],
    )
    def test_missing_acceptable_digest_closes_transport(
        self, tmp_path: Path, pin: PinShape
    ) -> None:
        transport = _FakeTransport({})
        output = tmp_path / "wheels"

        with pytest.raises(DownloadError, match="has no acceptable hash"):
            download_lock(LockInput(targets=_one({"foo": pin})), transport, output)

        assert transport.close_calls == 1
        assert transport.requested == []
        assert not output.exists()

    @pytest.mark.parametrize(
        "second_filename",
        ["foo-1.0-py3-none-any.whl", "FOO-1.0-py3-none-any.whl"],
        ids=["exact", "casefold"],
    )
    def test_filename_collision_closes_transport(
        self, tmp_path: Path, second_filename: str
    ) -> None:
        first = make_wheel_artifact(
            "foo",
            "1.0",
            sha256="a" * 64,
            size=4,
            url=f"https://example.com/{'foo'}-{'1.0'}.whl",
        )
        second = WheelArtifact(
            filename=second_filename,
            url="https://other.example.com/foo-1.0.whl",
            hashes=(("sha256", "b" * 64),),
        )
        pin = IndexPin(name="foo", version="1.0", index="pypi", wheels=(first, second))
        existing = tmp_path / first.filename
        existing.write_bytes(b"preserve me")
        transport = _FakeTransport({})

        with pytest.raises(DownloadError, match="different hash identities"):
            download_lock(LockInput(targets=_one({"foo": pin})), transport, tmp_path)

        assert existing.read_bytes() == b"preserve me"
        assert list(tmp_path.iterdir()) == [existing]

        assert transport.requested == []
        assert transport.closed
        assert transport.close_calls == 1

    def test_build_wheel_cache_refetches_a_changed_artifact(
        self, tmp_path: Path
    ) -> None:
        cache = BuildWheelCache(tmp_path / "cache")
        url = "https://example.com/foo-1.0.whl"

        def fetch(body: bytes, directory: str) -> list[str]:
            digest = hashlib.sha256(body).hexdigest()
            pin = _index_pin(wheel_sha=digest)
            transport = _FakeTransport({url: body})
            result = download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                tmp_path / directory,
                build_wheel_cache=cache,
            )
            [wheel] = result.written
            assert wheel.read_bytes() == body
            return transport.requested

        assert fetch(b"first", "cold") == [url]
        assert fetch(b"first", "warm") == []
        assert fetch(b"second", "changed") == [url]
        assert fetch(b"second", "repaired") == []

    def test_build_wheel_cache_does_not_hide_a_changed_local_file(
        self, tmp_path: Path
    ) -> None:
        source = tmp_path / "foo-1.0-py3-none-any.whl"
        source.write_bytes(b"changed")
        digest = hashlib.sha256(b"original").hexdigest()
        wheel = WheelArtifact(
            filename=source.name,
            url=source.as_uri(),
            hashes=(("sha256", digest),),
            local_path=source,
        )
        pin = IndexPin(name="foo", version="1.0", index="local", wheels=(wheel,))
        cache = BuildWheelCache(tmp_path / "cache")
        cache.put(wheel.url, b"original")

        with pytest.raises(DownloadError, match="sha256 mismatch"):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                _FakeTransport({}),
                tmp_path / "out",
                build_wheel_cache=cache,
            )

    def test_offline_download_uses_local_copy_with_matching_hash(
        self, tmp_path: Path
    ) -> None:
        content = b"mirrored wheel"
        digest = hashlib.sha256(content).hexdigest()
        remote = make_wheel_artifact("foo", "1.0", sha256=digest, size=len(content))
        source = tmp_path / "FOO-1.0-py3-none-any.whl"
        source.write_bytes(content)
        local = WheelArtifact(
            filename=source.name,
            url=source.as_uri(),
            hashes=remote.hashes,
            local_path=source,
        )
        pin = IndexPin(name="foo", version="1.0", index="local", wheels=(remote, local))
        transport = _FakeTransport({})
        output = tmp_path / "downloads"

        result = download_lock(
            LockInput(targets=_one({"foo": pin})), transport, output, offline=True
        )

        assert result.written == (output / remote.filename,)
        assert result.written[0].read_bytes() == content
        assert transport.requested == []

    def test_idempotent_skip_when_sha_matches(self, tmp_path: Path) -> None:
        wheel_bytes = b"BYTES"
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
        (tmp_path / "foo-1.0-py3-none-any.whl").write_bytes(wheel_bytes)
        pin = _index_pin(wheel_sha=wheel_sha)
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            tmp_path,
        )
        assert result.written == ()
        assert len(result.skipped) == 1
        assert transport.requested == []

    def test_overwrites_when_existing_hash_differs(self, tmp_path: Path) -> None:
        wheel_bytes = b"NEW"
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
        (tmp_path / "foo-1.0-py3-none-any.whl").write_bytes(b"OLD")
        pin = _index_pin(wheel_sha=wheel_sha)
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            tmp_path,
        )
        assert (tmp_path / "foo-1.0-py3-none-any.whl").read_bytes() == wheel_bytes
        assert len(result.written) == 1

    def test_interrupted_write_leaves_no_partial_at_target(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        wheel_bytes = b"WHEELDATA" * 64
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest()
        pin = _index_pin(wheel_sha=wheel_sha)
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})

        def crash(_src: object, _dst: object) -> None:
            msg = "interrupted mid-write"
            raise OSError(msg)

        monkeypatch.setattr("nab_index.atomic.os.replace", crash)

        with pytest.raises(OSError, match="interrupted mid-write"):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                tmp_path,
            )
        assert not (tmp_path / "foo-1.0-py3-none-any.whl").exists()
        assert list(tmp_path.iterdir()) == []

    def test_uppercase_recorded_digest_verifies(self, tmp_path: Path) -> None:
        wheel_bytes = b"WHEELDATA"
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest().upper()
        pin = _index_pin(wheel_sha=wheel_sha)
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            tmp_path,
        )
        assert len(result.written) == 1
        assert (tmp_path / "foo-1.0-py3-none-any.whl").read_bytes() == wheel_bytes

    def test_idempotent_skip_with_uppercase_recorded_digest(
        self, tmp_path: Path
    ) -> None:
        wheel_bytes = b"BYTES"
        wheel_sha = hashlib.sha256(wheel_bytes).hexdigest().upper()
        (tmp_path / "foo-1.0-py3-none-any.whl").write_bytes(wheel_bytes)
        pin = _index_pin(wheel_sha=wheel_sha)
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            tmp_path,
        )
        assert result.written == ()
        assert len(result.skipped) == 1
        assert transport.requested == []

    def test_sha_mismatch_raises(self, tmp_path: Path) -> None:
        wheel_bytes = b"REAL"
        pin = _index_pin(wheel_sha="0" * 64)  # advertised sha is wrong
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})
        with pytest.raises(DownloadError, match="sha256 mismatch"):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                tmp_path,
            )
        assert transport.closed
        assert transport.close_calls == 1

    def test_http_error_becomes_download_error(self, tmp_path: Path) -> None:
        pin = _index_pin(wheel_sha="a" * 64)
        transport = _FakeTransport(
            {"https://example.com/foo-1.0.whl": b"x"}, status_code=503
        )
        with pytest.raises(
            DownloadError, match=r"failed to fetch foo-1\.0-py3-none-any"
        ):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                tmp_path,
            )

    def test_failure_cancels_sibling_downloads(self, tmp_path: Path) -> None:
        """One task raising cancels the in-flight siblings, then closes the transport."""
        fail_pin = _index_pin(name="fail", wheel_sha="0" * 64)
        slow_pin = _index_pin(name="slow", wheel_sha="a" * 64)

        cancelled = asyncio.Event()

        class _MixedTransport:
            def __init__(self) -> None:
                self.closed = False
                self.close_calls = 0
                self.requested: list[str] = []

            async def get(
                self,
                url: str,
                *,
                headers: dict[str, str] | None = None,
            ) -> _FakeResponse:
                del headers
                self.requested.append(url)
                if "fail" in url:
                    return _FakeResponse(content=b"REAL", url=url)
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                return _FakeResponse(content=b"slow", url=url)  # pragma: no cover

            async def aclose(self) -> None:
                self.close_calls += 1
                self.closed = True

        transport = _MixedTransport()
        with pytest.raises(DownloadError, match="sha256 mismatch"):
            download_lock(
                LockInput(targets=_one({"fail": fail_pin, "slow": slow_pin})),
                transport,
                tmp_path,
                max_concurrency=2,
            )
        assert cancelled.is_set()

        assert transport.closed
        assert transport.close_calls == 1

    def test_creates_output_dir(self, tmp_path: Path) -> None:
        target = tmp_path / "nested" / "vendor"
        download_lock(
            LockInput(targets=_one({})),
            _FakeTransport({}),
            target,
        )
        assert target.is_dir()

    def test_rejects_parent_escape_filename(self, tmp_path: Path) -> None:
        payload = b"EVIL"
        sha = hashlib.sha256(payload).hexdigest()
        wheel = WheelArtifact(
            filename="../escaped.whl",
            url="https://example.com/foo-1.0.whl",
            hashes=(("sha256", sha),),
            size=4,
        )
        pin = IndexPin(
            name="foo", version="1.0", index="pypi", sdist=None, wheels=(wheel,)
        )
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": payload})
        output_dir = tmp_path / "wheels"
        with pytest.raises(DownloadError, match="unsafe"):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                output_dir,
            )
        assert not (tmp_path / "escaped.whl").exists()

    def test_rejects_index_injectable_traversal_filename(self, tmp_path: Path) -> None:
        # A malicious index serving "foo" can return this filename: it parses as
        # name "foo" version "1.0" (so the resolver pins it) while the tail carries
        # the traversal into the join at the write site.
        payload = b"EVIL"
        sha = hashlib.sha256(payload).hexdigest()
        wheel = WheelArtifact(
            filename="foo-1.0-py3-none-any/../../../evil.whl",
            url="https://example.com/foo-1.0.whl",
            hashes=(("sha256", sha),),
            size=4,
        )
        pin = IndexPin(
            name="foo", version="1.0", index="pypi", sdist=None, wheels=(wheel,)
        )
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": payload})
        with pytest.raises(DownloadError, match="unsafe"):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                tmp_path / "wheels",
            )
        assert not (tmp_path.parent / "evil.whl").exists()


class TestLocalIndexArtefacts:
    """Artefacts resolved from a local file:// (find-links) index."""

    def test_entry_carries_local_path(self, tmp_path: Path) -> None:
        wheel = WheelArtifact(
            filename="foo-1.0-py3-none-any.whl",
            url=(tmp_path / "foo-1.0-py3-none-any.whl").as_uri(),
            hashes=(("sha256", "a" * 64),),
            local_path=tmp_path / "foo-1.0-py3-none-any.whl",
        )
        pin = IndexPin(name="foo", version="1.0", index="local", wheels=(wheel,))
        (entry,) = list(iter_artifacts(LockInput(targets=_one({"foo": pin}))))
        assert entry.local_path == tmp_path / "foo-1.0-py3-none-any.whl"

    def test_wheel_and_sdist_copied_from_disk(self, tmp_path: Path) -> None:
        src = tmp_path / "wheelhouse"
        src.mkdir()
        out = tmp_path / "out"
        wheel_bytes = b"WHEELDATA"
        sdist_bytes = b"SDISTDATA"
        wheel_file = src / "foo-1.0-py3-none-any.whl"
        sdist_file = src / "foo-1.0.tar.gz"
        wheel_file.write_bytes(wheel_bytes)
        sdist_file.write_bytes(sdist_bytes)
        wheel = WheelArtifact(
            filename="foo-1.0-py3-none-any.whl",
            url=wheel_file.as_uri(),
            hashes=(("sha256", hashlib.sha256(wheel_bytes).hexdigest()),),
            local_path=wheel_file,
        )
        sdist = SdistArtifact(
            filename="foo-1.0.tar.gz",
            url=sdist_file.as_uri(),
            hashes=(("sha256", hashlib.sha256(sdist_bytes).hexdigest()),),
            local_path=sdist_file,
        )
        pin = IndexPin(
            name="foo", version="1.0", index="local", sdist=sdist, wheels=(wheel,)
        )
        # The transport would serve the wrong bytes; a local artefact must
        # never reach it.
        transport = _FakeTransport(
            {wheel_file.as_uri(): b"WRONG", sdist_file.as_uri(): b"WRONG"}
        )
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            out,
        )
        assert (out / "foo-1.0-py3-none-any.whl").read_bytes() == wheel_bytes
        assert (out / "foo-1.0.tar.gz").read_bytes() == sdist_bytes
        assert len(result.written) == 2
        assert transport.requested == []

    def test_file_url_archive_copied_from_disk(self, tmp_path: Path) -> None:
        src = tmp_path / "wheelhouse"
        src.mkdir()
        out = tmp_path / "out"
        archive_bytes = b"ARCHIVEDATA"
        archive_file = src / "foo-1.0.0.tar.gz"
        archive_file.write_bytes(archive_bytes)
        pin = ArchivePin(
            name="foo",
            version="1.0.0",
            url=archive_file.as_uri(),
            hashes=(("sha256", hashlib.sha256(archive_bytes).hexdigest()),),
        )
        transport = _FakeTransport({archive_file.as_uri(): b"WRONG"})
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            out,
        )
        assert (out / "foo-1.0.0.tar.gz").read_bytes() == archive_bytes
        assert len(result.written) == 1
        assert transport.requested == []

    def test_missing_local_file_raises_download_error(self, tmp_path: Path) -> None:
        missing = tmp_path / "gone" / "foo-1.0-py3-none-any.whl"
        wheel = WheelArtifact(
            filename="foo-1.0-py3-none-any.whl",
            url=missing.as_uri(),
            hashes=(("sha256", "a" * 64),),
            local_path=missing,
        )
        pin = IndexPin(name="foo", version="1.0", index="local", wheels=(wheel,))
        with pytest.raises(
            DownloadError, match=r"failed to read foo-1\.0-py3-none-any"
        ):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                _FakeTransport({}),
                tmp_path / "out",
            )


class TestOffline:
    """``offline=True`` refuses every artefact that needs an HTTP fetch."""

    def test_refuses_before_touching_the_transport(self, tmp_path: Path) -> None:
        wheel_bytes = b"WHEELDATA"
        pin = _index_pin(wheel_sha=hashlib.sha256(wheel_bytes).hexdigest())
        transport = _FakeTransport({"https://example.com/foo-1.0.whl": wheel_bytes})
        with pytest.raises(
            DownloadError,
            match=(
                r"foo==1\.0: artefact fetch unavailable in offline mode"
                r" \(foo-1\.0-py3-none-any\.whl\)"
            ),
        ):
            download_lock(
                LockInput(targets=_one({"foo": pin})),
                transport,
                tmp_path,
                offline=True,
            )
        assert transport.requested == []
        assert list(tmp_path.iterdir()) == []

    def test_already_present_file_still_succeeds(self, tmp_path: Path) -> None:
        wheel_bytes = b"BYTES"
        (tmp_path / "foo-1.0-py3-none-any.whl").write_bytes(wheel_bytes)
        pin = _index_pin(wheel_sha=hashlib.sha256(wheel_bytes).hexdigest())
        transport = _FakeTransport({})
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            transport,
            tmp_path,
            offline=True,
        )
        assert len(result.skipped) == 1
        assert result.written == ()
        assert transport.requested == []

    def test_local_path_artefact_still_succeeds(self, tmp_path: Path) -> None:
        src = tmp_path / "wheelhouse"
        src.mkdir()
        out = tmp_path / "out"
        wheel_bytes = b"WHEELDATA"
        wheel_file = src / "foo-1.0-py3-none-any.whl"
        wheel_file.write_bytes(wheel_bytes)
        wheel = WheelArtifact(
            filename="foo-1.0-py3-none-any.whl",
            url=wheel_file.as_uri(),
            hashes=(("sha256", hashlib.sha256(wheel_bytes).hexdigest()),),
            local_path=wheel_file,
        )
        pin = IndexPin(name="foo", version="1.0", index="local", wheels=(wheel,))
        result = download_lock(
            LockInput(targets=_one({"foo": pin})),
            _FakeTransport({}),
            out,
            offline=True,
        )
        assert (out / "foo-1.0-py3-none-any.whl").read_bytes() == wheel_bytes
        assert len(result.written) == 1


def test_download_entry_is_a_dataclass() -> None:
    e = DownloadEntry(
        package="foo",
        version="1.0",
        filename="x.whl",
        url="https://x",
        hash_algo="sha256",
        digest="a" * 64,
    )
    # frozen dataclass guarantees structural equality and hashability
    assert e == DownloadEntry(
        package="foo",
        version="1.0",
        filename="x.whl",
        url="https://x",
        hash_algo="sha256",
        digest="a" * 64,
    )
    assert hash(e)


def test_download_from_a_running_event_loop(tmp_path: Path) -> None:
    payload = b"wheel bytes"
    pin = _index_pin(wheel_sha=hashlib.sha256(payload).hexdigest())
    (wheel,) = pin.wheels
    request_id: ContextVar[str] = ContextVar("request_id")

    class Transport(_FakeTransport):
        @override
        async def get(
            self, url: str, *, headers: dict[str, str] | None = None
        ) -> _FakeResponse:
            assert request_id.get() == "wheel download"
            return await super().get(url, headers=headers)

    transport = Transport({wheel.url: payload})

    async def download() -> None:
        request_id.set("wheel download")
        result = download_lock(
            LockInput(targets=_one({"foo": pin})), transport, tmp_path
        )
        assert result.written == (tmp_path / wheel.filename,)

    asyncio.run(download())
    assert (tmp_path / wheel.filename).read_bytes() == payload
    assert transport.close_calls == 1


def test_invalid_download_from_a_running_loop_closes_its_transport(
    tmp_path: Path,
) -> None:
    transport = _FakeTransport({})

    async def attempt() -> None:
        with pytest.raises(ValueError, match="max_concurrency"):
            download_lock(LockInput(), transport, tmp_path, max_concurrency=0)

    asyncio.run(attempt())
    assert transport.close_calls == 1
