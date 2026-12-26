"""Tests for the ``nab cache`` subcommand and its enumeration helpers."""

from __future__ import annotations

import errno
import json
import os
import shutil
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from pathlib import Path

import pytest

from nab import _run as nab_run
from nab._commands.cache import cache_command
from nab.cli import run
from nab.config.discovery import SourceRoots
from nab_index.cache import CachePolicy, OnDiskCache, dependency_inputs
from nab_index.cache._parsed_listing import encode as _encode_parsed
from nab_index.cache._store import (
    CACHE_VERSION_SDIST,
    CACHE_VERSION_SIMPLE,
    CACHE_VERSION_SIMPLE_PARSED,
)

# Derived so a bucket-version bump does not need every path updated.
SIMPLE_BUCKET = f"simple-{CACHE_VERSION_SIMPLE}"
PARSED_BUCKET = f"simple-parsed-{CACHE_VERSION_SIMPLE_PARSED}"
SDIST_BUCKET = f"sdist-{CACHE_VERSION_SDIST}"

_FRESH = CachePolicy(fetched_at=0, max_age=600, etag=None)

# Stands in for a body nested past the decoder's guard (``refuse_over_nested``).
_OVER_NESTED = b"[[[]]]"


# Relative to tmp_path, which the fixture below points discovery at.
_USER_TOML = Path("usr") / "nab.toml"
_PROJECT_TOML = Path("proj") / "nab.toml"


@pytest.fixture(autouse=True)
def config_anchors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Point config discovery at a tmp tree so the real ~/.config is never read.

    The returned list records the anchor each lookup was given.
    """
    roots = SourceRoots(
        system_toml=tmp_path / "sys" / "nab.toml",
        user_toml=tmp_path / _USER_TOML,
        project_dir=tmp_path / _PROJECT_TOML.parent,
    )
    anchors: list[Path] = []

    def _roots(pyproject: Path) -> SourceRoots:
        anchors.append(pyproject)
        return roots

    monkeypatch.setattr(nab_run, "config_search_roots", _roots)
    monkeypatch.delenv("NAB_CACHE_DIR", raising=False)
    return anchors


def _write_toml(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _symlink_or_skip(
    link: Path, target: Path, *, target_is_directory: bool = False
) -> None:
    try:
        link.symlink_to(target, target_is_directory=target_is_directory)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not supported on this platform")


def _run_cache(args: list[str], *, status: int = 0) -> None:
    """Drive ``nab cache`` the way ``main`` does, asserting how it ended."""
    assert run(("cache", *args)) == status


def _populate(root: Path) -> OnDiskCache:
    """Write one valid entry of each kind under ``root`` and return the cache."""
    cache = OnDiskCache(root, "https://pypi.org/simple")
    cache.put_simple("foo", b'{"files": []}', _FRESH)
    cache.put_simple_parsed("foo", _encode_parsed([], "0" * 64))
    cache.put_negative("bar", _FRESH)
    cache.put_metadata("foo", "https://example.com/foo.whl", "Name: foo\n")
    cache.put_sdist_files("foo", "1.0", "Name: foo\n", None)
    return cache


class TestCacheDir:
    def test_default_uses_xdg(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xc"))
        _run_cache(["dir"])
        captured = capsys.readouterr()
        assert captured.out == f"{tmp_path / 'xc' / 'nab'}\n"
        assert captured.err == ""

    def test_the_path_survives_quiet(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """stdout is the artefact, so ``-qq`` does not suppress it.

        The verb returns the path on stdout. Quieting it would leave
        ``$(nab cache dir -qq)`` empty.
        """
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xc"))
        _run_cache(["dir", "-qq"])

        assert capsys.readouterr().out == f"{tmp_path / 'xc' / 'nab'}\n"

    def test_default_falls_back_to_home(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        monkeypatch.setattr(nab_run.Path, "home", lambda: tmp_path)
        _run_cache(["dir"])
        captured = capsys.readouterr()
        assert captured.out == f"{tmp_path / '.cache' / 'nab'}\n"

    def test_explicit_cache_dir(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "cc"
        _run_cache(["dir", "--cache-dir", str(target)])
        captured = capsys.readouterr()
        assert captured.out == f"{target}\n"
        assert captured.err == ""

    @pytest.mark.parametrize("value", ["", "   "])
    def test_explicit_blank_cache_dir_is_refused(
        self, value: str, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run_cache(["dir", "--cache-dir", value], status=1)
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "--cache-dir must be a non-empty path" in captured.err

    def test_explicit_working_directory_is_accepted(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run_cache(["dir", "--cache-dir", "."])
        assert capsys.readouterr().out == ".\n"

    def test_prints_even_when_missing(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "never-created"
        _run_cache(["dir", "--cache-dir", str(target)])
        assert capsys.readouterr().out == f"{target}\n"


class TestLayeredCacheDir:
    """Without ``--cache-dir`` the root comes off the config ladder."""

    def test_user_toml_sets_root(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "user-declared"
        _write_toml(tmp_path / _USER_TOML, f'cache-dir = "{target.as_posix()}"\n')
        _run_cache(["dir"])
        assert capsys.readouterr().out == f"{target}\n"

    def test_project_toml_sets_root(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        target = tmp_path / "project-declared"
        _write_toml(tmp_path / _PROJECT_TOML, f'cache-dir = "{target.as_posix()}"\n')
        _run_cache(["dir"])
        assert capsys.readouterr().out == f"{target}\n"

    def test_env_var_sets_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        target = tmp_path / "env-declared"
        monkeypatch.setenv("NAB_CACHE_DIR", str(target))
        _run_cache(["dir"])
        assert capsys.readouterr().out == f"{target}\n"

    def test_env_var_beats_user_toml(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        declared = tmp_path / "user-declared"
        _write_toml(tmp_path / _USER_TOML, f'cache-dir = "{declared.as_posix()}"\n')
        target = tmp_path / "env-declared"
        monkeypatch.setenv("NAB_CACHE_DIR", str(target))
        _run_cache(["dir"])
        assert capsys.readouterr().out == f"{target}\n"

    def test_flag_beats_env_var(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("NAB_CACHE_DIR", str(tmp_path / "env-declared"))
        target = tmp_path / "flagged"
        _run_cache(["dir", "--cache-dir", str(target)])
        assert capsys.readouterr().out == f"{target}\n"

    def test_verify_reads_layered_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = tmp_path / "env-declared"
        _populate(root)
        policy_path = root / SIMPLE_BUCKET / "pypi" / "foo.policy"
        policy_path.write_bytes(b"not json")
        monkeypatch.setenv("NAB_CACHE_DIR", str(root))
        _run_cache(["verify"], status=1)
        assert str(policy_path) in capsys.readouterr().out

    def test_clear_empties_layered_root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        root = tmp_path / "env-declared"
        _populate(root)
        monkeypatch.setenv("NAB_CACHE_DIR", str(root))
        _run_cache(["clear"])
        assert not (root / SIMPLE_BUCKET).exists()
        assert not (root / "metadata-v2").exists()
        assert str(root) in capsys.readouterr().err

    def test_bad_layer_value_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_toml(tmp_path / _USER_TOML, "cache-dir = 5\n")

        _run_cache(["dir"], status=1)

        assert "config error" in capsys.readouterr().err

    def test_nul_layer_value_exits_one(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_toml(tmp_path / _PROJECT_TOML, 'cache-dir = "/c/\\u0000x"\n')

        _run_cache(["verify"], status=1)

        assert "is not a usable filesystem path" in capsys.readouterr().err

    def test_discovery_anchored_at_working_dir(
        self, config_anchors: list[Path], capsys: pytest.CaptureFixture[str]
    ) -> None:
        _run_cache(["dir"])
        capsys.readouterr()
        assert config_anchors == [Path("pyproject.toml")]

    def test_flag_wins_over_bad_value(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_toml(tmp_path / _PROJECT_TOML, "cache-dir = 5\n")
        target = tmp_path / "flagged"
        _run_cache(["dir", "--cache-dir", str(target)])
        captured = capsys.readouterr()
        assert captured.out == f"{target}\n"
        assert captured.err == ""

    def test_flag_wins_over_unparsable_toml(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _write_toml(tmp_path / _PROJECT_TOML, "cache-dir = \n")
        target = tmp_path / "flagged"
        _run_cache(["clear", "--cache-dir", str(target)])
        assert str(target) in capsys.readouterr().err

    def test_pyproject_layer_not_read(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """pyproject cannot carry a USER-scope key, so it is not consulted."""
        _write_toml(tmp_path / _PROJECT_TOML.parent / "pyproject.toml", "[project\n")
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xc"))
        _run_cache(["dir"])
        captured = capsys.readouterr()
        assert captured.out == f"{tmp_path / 'xc' / 'nab'}\n"
        assert captured.err == ""


class TestCacheVerify:
    def test_reports_corrupt_entry(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        _populate(root)
        policy_path = root / SIMPLE_BUCKET / "pypi" / "foo.policy"
        policy_path.write_bytes(b"damaged policy")
        retired = root / "sdist-v1" / "bad.json"
        retired.parent.mkdir()
        retired.write_bytes(b"not JSON")

        _run_cache(["verify", "--cache-dir", str(root)], status=1)
        captured = capsys.readouterr()

        assert str(retired) not in captured.out
        assert str(policy_path) in captured.out
        assert "cache record checksum invalid" in captured.out
        assert captured.err == ""

    def test_the_listing_survives_quiet_and_the_status_reports_it(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The listing is the artefact, so ``-qq`` keeps it.

        A script redirecting stdout still gets the report, and reads the
        status rather than the stream to learn the cache is not clean.
        """
        root = tmp_path / "cache"
        _populate(root)
        parsed_path = root / PARSED_BUCKET / "pypi" / "foo.parsed"
        parsed_path.write_bytes(b"not json data")

        _run_cache(["verify", "-qq", "--cache-dir", str(root)], status=1)

        assert str(parsed_path) in capsys.readouterr().out

    def test_silent_on_clean_cache(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        _populate(root)
        _run_cache(["verify", "--cache-dir", str(root)])
        captured = capsys.readouterr()
        assert captured.err == ""
        assert captured.out == ""

    def test_reports_corrupt_parsed_entry(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        cache = _populate(root)
        parsed_path = root / PARSED_BUCKET / "pypi" / "foo.parsed"
        cache.put_simple_parsed("foo", b"not json data")
        _run_cache(["verify", "--cache-dir", str(root)], status=1)
        out = capsys.readouterr().out

        assert str(parsed_path) in out
        assert "not valid JSON" in out

    def test_reports_over_nested_parsed_entry(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        refuse_over_nested: Callable[[bytes], AbstractContextManager[None]],
    ) -> None:
        root = tmp_path / "cache"
        cache = _populate(root)
        parsed_path = root / PARSED_BUCKET / "pypi" / "foo.parsed"
        cache.put_simple_parsed("foo", _OVER_NESTED)
        with refuse_over_nested(_OVER_NESTED):
            _run_cache(["verify", "--cache-dir", str(root)], status=1)
        out = capsys.readouterr().out

        assert str(parsed_path) in out
        assert "nested too deeply to decode" in out

    def test_does_not_read_through_symlinked_bucket(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "foo.policy").write_bytes(b"not json")
        root = tmp_path / "cache"
        root.mkdir()
        _symlink_or_skip(root / SIMPLE_BUCKET, outside, target_is_directory=True)
        _run_cache(["verify", "--cache-dir", str(root)])

        assert capsys.readouterr().out == ""

    def test_refuses_file_root(self, tmp_path: Path) -> None:
        target = tmp_path / "file"
        target.write_text("x")

        _run_cache(["verify", "--cache-dir", str(target)], status=1)

    def test_refuses_non_cache_dir(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "home"
        root.mkdir()
        (root / "important.txt").write_text("data")

        _run_cache(["verify", "--cache-dir", str(root)], status=1)

        assert "important.txt" in {p.name for p in root.iterdir()}
        assert "cache" in capsys.readouterr().err


class TestCacheClear:
    def test_empties_buckets_keeps_sibling(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        _populate(root)
        (root / "simple-neg-v0").mkdir()
        (root / "metadata-v1").mkdir()
        sibling = root / "unrelated.txt"
        sibling.write_text("keep me")
        _run_cache(["clear", "--cache-dir", str(root)])
        assert not (root / SIMPLE_BUCKET).exists()
        assert not (root / "simple-neg-v0").exists()
        assert not (root / "metadata-v1").exists()
        assert not (root / SDIST_BUCKET).exists()
        assert sibling.read_text() == "keep me"
        assert str(root) in capsys.readouterr().err

    def test_clear_generated_metadata_preserves_downloaded_metadata(
        self, tmp_path: Path
    ) -> None:
        cache = _populate(tmp_path)
        private = OnDiskCache(tmp_path, "https://example.com/simple")
        for index in (cache, private):
            index.put_built_metadata("foo", "archive-build", "Name: foo\n")

        _run_cache(["clear", "build-metadata", "--cache-dir", str(tmp_path)])

        assert cache.get_built_metadata("foo", "archive-build") is None
        assert private.get_built_metadata("foo", "archive-build") is None
        assert cache.get_metadata("foo", "https://example.com/foo.whl") == "Name: foo\n"
        assert cache.get_simple("foo") is not None

    @pytest.mark.parametrize(
        ("kind", "removed"),
        [
            ("simple", {"simple-v5", "simple-parsed-v2", "simple-neg-v1"}),
            ("metadata", {"metadata-v2"}),
            ("build-metadata", {"build-metadata-v1"}),
            ("build-wheels", {"build-wheels-v1", "build-wheels-unpacked-v1"}),
            ("sdist", {"sdist-v0", "sdist-v1", "sdist-v2", "sdist-v3"}),
            ("dependency-inputs", {"dependency-inputs-v1"}),
            ("vcs", {"vcs", "vcs-v1"}),
            ("archive", {"archive", "archive-v2"}),
        ],
    )
    def test_clear_only_the_selected_kind(
        self, tmp_path: Path, kind: str, removed: set[str]
    ) -> None:
        buckets = {
            "simple-v5",
            "simple-parsed-v2",
            "simple-neg-v1",
            "metadata-v2",
            "build-metadata-v1",
            "build-wheels-v1",
            "build-wheels-unpacked-v1",
            "sdist-v0",
            "sdist-v1",
            "sdist-v2",
            "sdist-notes",
            "sdist-v3",
            "dependency-inputs-v1",
            "vcs",
            "vcs-v1",
            "archive",
            "archive-v2",
            "unrelated",
            "build-metadata-notes",
            "build-wheels-notes",
        }
        for bucket in buckets:
            (tmp_path / bucket).mkdir()

        _run_cache(["clear", kind, "--cache-dir", str(tmp_path)])

        assert {path.name for path in tmp_path.iterdir()} == buckets - removed

    @pytest.mark.parametrize(
        "words",
        [
            ["clear", "unknown"],
            ["clear", "None"],
            ["dir", "metadata"],
            ["verify", "metadata"],
        ],
    )
    def test_invalid_selection_leaves_the_cache_intact(
        self, tmp_path: Path, words: list[str]
    ) -> None:
        cache = _populate(tmp_path)
        _run_cache([*words, "--cache-dir", str(tmp_path)], status=2)
        assert cache.get_simple("foo") is not None

    def test_refuses_non_cache_dir(self, tmp_path: Path) -> None:
        root = tmp_path / "home"
        root.mkdir()
        (root / "important.txt").write_text("data")

        _run_cache(["clear", "--cache-dir", str(root)], status=1)

        assert (root / "important.txt").read_text() == "data"

    def test_does_not_follow_symlink_out(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "keep.txt").write_text("precious")
        root = tmp_path / "cache"
        root.mkdir()
        (root / SIMPLE_BUCKET).mkdir()
        _symlink_or_skip(root / "metadata-v1", outside, target_is_directory=True)
        _run_cache(["clear", "--cache-dir", str(root)])
        assert (outside / "keep.txt").read_text() == "precious"
        assert not (root / SIMPLE_BUCKET).exists()
        assert not (root / "metadata-v1").exists()

    def test_nonexistent_root_is_noop(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "never"
        _run_cache(["clear", "--cache-dir", str(root)])
        assert str(root) in capsys.readouterr().err
        assert not root.exists()

    def test_leaves_bucket_named_file(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        _populate(root)
        foreign = root / "metadata-v1"
        foreign.write_text("mine")
        _run_cache(["clear", "--cache-dir", str(root)])
        assert not (root / SIMPLE_BUCKET).exists()
        assert foreign.read_text() == "mine"
        assert str(root) in capsys.readouterr().err

    def test_refuses_root_whose_only_bucket_named_child_is_a_file(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "home"
        root.mkdir()
        (root / "metadata-notes.txt").write_text("data")

        _run_cache(["clear", "--cache-dir", str(root)], status=1)

        assert (root / "metadata-notes.txt").read_text() == "data"


class TestCacheSourceTrees:
    """The vcs and archive trees a resolve writes under the same root."""

    @staticmethod
    def _populate_source_trees(root: Path) -> None:
        clone = root / "vcs" / "vcs" / "0123456789abcdef" / ("a" * 40)
        clone.mkdir(parents=True)
        (clone / "pyproject.toml").write_text("[project]\n")
        extracted = root / "archive" / ("b" * 64)
        extracted.mkdir(parents=True)
        (extracted / "pyproject.toml").write_text("[project]\n")

    def test_clear_returns_the_cache_to_cold(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        _populate(root)
        self._populate_source_trees(root)
        _run_cache(["clear", "--cache-dir", str(root)])
        assert list(root.iterdir()) == []
        assert str(root) in capsys.readouterr().err

    def test_verify_and_clear_accept_a_source_only_root(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        root = tmp_path / "cache"
        self._populate_source_trees(root)
        _run_cache(["verify", "--cache-dir", str(root)])
        assert capsys.readouterr().err == ""
        _run_cache(["clear", "--cache-dir", str(root)])
        assert list(root.iterdir()) == []
        _run_cache(["clear", "--cache-dir", str(root)])
        assert str(root) in capsys.readouterr().err


def test_verify_and_clear_dependency_input_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "cache"
    bucket = root / dependency_inputs.BUCKET
    digest = "a" * 64
    dependency_inputs.write_text(bucket, digest, "pyproject.toml", "[project]")
    (record,) = bucket.rglob("*.json")
    notes = root / "notes.txt"
    notes.write_text("keep")

    _run_cache(["verify", "--cache-dir", str(root)])
    assert not capsys.readouterr().out

    data = json.loads(record.read_text())
    data["content"] = "changed"
    record.write_text(json.dumps(data))
    _run_cache(["verify", "--cache-dir", str(root)], status=1)
    assert f"{record}: dependency input checksum mismatch" in capsys.readouterr().out

    _run_cache(["clear", "--cache-dir", str(root)])
    assert not bucket.exists()
    assert notes.read_text() == "keep"


def test_disappearing_bucket_does_not_identify_a_foreign_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / SIMPLE_BUCKET

    def stale_listing(_root: Path) -> Iterator[Path]:
        yield missing

    monkeypatch.setattr(Path, "iterdir", stale_listing)

    _run_cache(["verify", "--cache-dir", str(tmp_path)], status=1)
    assert "does not look like a nab cache directory" in capsys.readouterr().err


@pytest.mark.parametrize("action", ["verify", "clear"])
def test_root_listing_error_names_the_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    action: str,
) -> None:
    def denied(path: Path) -> Iterator[Path]:
        raise PermissionError(errno.EACCES, "permission denied", str(path))

    monkeypatch.setattr(Path, "iterdir", denied)
    _run_cache([action, "--cache-dir", str(tmp_path)], status=1)
    assert f"cannot inspect cache {tmp_path}" in capsys.readouterr().err


def test_verify_reports_a_directory_it_cannot_scan_and_checks_other_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "cache"
    blocked = root / "metadata-v2" / "unavailable"
    blocked.mkdir(parents=True)
    invalid = root / SDIST_BUCKET / "bad.record"
    invalid.parent.mkdir()
    invalid.write_bytes(b"bad record")
    scandir = os.scandir

    def scan(
        path: str | Path | int,
    ) -> AbstractContextManager[Iterator[os.DirEntry[str]]]:
        if path == blocked or path == str(blocked):
            raise PermissionError(errno.EACCES, "permission denied", str(blocked))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", scan)
    _run_cache(["verify", "--cache-dir", str(root)], status=1)
    report = capsys.readouterr().out
    assert f"{blocked}: unreadable: permission denied" in report
    assert str(invalid) in report


def test_clear_reports_bucket_removal_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    bucket = tmp_path / SIMPLE_BUCKET
    bucket.mkdir()

    def busy(path: Path) -> None:
        raise OSError(errno.EBUSY, "directory busy", str(path))

    monkeypatch.setattr(shutil, "rmtree", busy)
    _run_cache(["clear", "--cache-dir", str(tmp_path)], status=1)
    assert str(bucket) in capsys.readouterr().err
    assert bucket.is_dir()


class TestCacheUnknownAction:
    def test_unknown_action_passed_directly(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="unknown cache action 'frobnicate'"):
            # Exercise a direct call outside the declared action literals.
            cache_command(
                "frobnicate",  # pyright: ignore[reportArgumentType]
                cache_dir=tmp_path,
            )

    def test_unknown_action_is_a_usage_refusal(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """The parser refuses a verb outside the declared set, so the body never runs."""
        _run_cache(["frobnicate", "--cache-dir", str(tmp_path)], status=2)

        err = capsys.readouterr().err
        assert "invalid value 'frobnicate' for 'action'" in err
        assert "choose from dir, verify, clear" in err
