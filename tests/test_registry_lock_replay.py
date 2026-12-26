"""Source identity is part of the verified registry result."""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple
from unittest.mock import patch

import pytest

import nab_candidates
from nab._commands import _registry_lock
from nab._commands import lock as _lock
from nab.cli import run
from nab_index.cache import CachePolicy, LockResultCache, OnDiskCache
from nab_index.cache._parsed_listing import encode
from nab_project import toml_io, toml_writer
from nab_provider.testing import make_metadata, make_wheel

from ._subprocess import run_python


class WarmRegistry(NamedTuple):
    target: Path
    result: LockResultCache
    args: tuple[str, ...]


@pytest.fixture
def warm_registry(
    hermetic_roots: Path, monkeypatch: pytest.MonkeyPatch
) -> WarmRegistry:
    project = hermetic_roots / "pyproject.toml"
    project.write_text(
        '[project]\nname="app"\ndependencies=["demo"]\n', encoding="utf-8"
    )
    directory = hermetic_roots / "cache"
    target = project.with_name("pylock.toml")
    cache = OnDiskCache(directory, "https://pypi.org/simple/")
    file = make_wheel("1.0", package="demo", hashes=(("sha256", "a" * 64),))
    digest = cache.put_simple(
        "demo", b"listing", CachePolicy(int(time.time()), 3600, None)
    )
    assert digest is not None
    cache.put_simple_parsed("demo", encode([file], digest))
    assert file.metadata_url is not None
    cache.put_metadata("demo", file.metadata_url, make_metadata("demo", "1.0"))

    monkeypatch.chdir(hermetic_roots)
    args = (
        "lock",
        "--cache-dir",
        str(directory),
        "--http-backend",
        "httpx2",
        "--lock-policy",
        "reuse",
    )
    assert run(args) == 0
    target.unlink()
    assert run(args) == 0
    result = LockResultCache(directory, target)
    assert result.read() is not None
    return WarmRegistry(target, result, args)


def test_reuse_restores_a_missing_registry_lock(
    warm_registry: WarmRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, args = warm_registry
    original = toml_io.load_path(target)

    def fail_if_resolving(*_args: object, **_kwargs: object) -> None:
        msg = "a checked result already covers this fresh registry lock"
        raise AssertionError(msg)

    with monkeypatch.context() as observe:
        observe.setattr(_lock, "_resolved_lock_input", fail_if_resolving)
        target.unlink()
        assert run(args) == 0
    restored = toml_io.load_path(target)

    assert restored["packages"] == original["packages"]
    original_settings = toml_io.tool_nab_section(original)
    restored_settings = toml_io.tool_nab_section(restored)
    assert toml_io.is_table(original_settings)
    assert toml_io.is_table(restored_settings)
    assert restored_settings["validation"] == original_settings["validation"]

    target.write_text("invalid TOML", encoding="utf-8")
    with patch.object(
        _lock, "_resolved_lock_input", wraps=_lock._resolved_lock_input
    ) as solve:
        assert run(args) == 0
        solve.assert_called_once()


def test_registry_result_tracks_changes_to_candidate_selection(
    warm_registry: WarmRegistry, tmp_path: Path
) -> None:
    target, result, args = warm_registry
    original = toml_io.load_path(target)
    cached = result.read()
    assert cached is not None
    assert nab_candidates.__file__ is not None

    # Run the CLI with a private editable copy of the candidate package.
    source_root = tmp_path / "sources"
    candidate = source_root / "nab_candidates"
    shutil.copytree(
        Path(nab_candidates.__file__).parent,
        candidate,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(
            filter(None, (str(source_root), os.environ.get("PYTHONPATH")))
        ),
        "XDG_CONFIG_HOME": str(tmp_path / "usr"),
    }
    command = ("-m", "nab", *args)

    target.unlink()
    finished = run_python(*command, cwd=target.parent, env=env, timeout=30)

    assert finished.returncode == 0, finished.stderr
    assert result.read() == cached

    source = candidate / "__init__.py"
    source.write_text(
        source.read_text(encoding="utf-8") + "\n# A local source edit.\n",
        encoding="utf-8",
    )
    target.unlink()
    finished = run_python(*command, cwd=target.parent, env=env, timeout=30)

    assert finished.returncode == 0, finished.stderr

    refreshed = result.read()
    assert refreshed is not None
    assert (
        json.loads(refreshed.split(b"\n", 1)[0])[0]
        != json.loads(cached.split(b"\n", 1)[0])[0]
    )
    assert toml_io.load_path(target)["packages"] == original["packages"]


@pytest.mark.parametrize(
    "change",
    [
        "header",
        "selection",
        "provenance",
        "provenance-table",
        "inputs",
        "solver",
        "evidence",
        "timestamp",
    ],
)
def test_reuse_resolves_again_when_the_saved_result_cannot_be_verified(
    warm_registry: WarmRegistry, change: str
) -> None:
    target, result, args = warm_registry
    packages = toml_io.load_path(target)["packages"]
    cached = result.read()
    assert cached is not None
    header, raw = cached.split(b"\n", 1)
    data = json.loads(header)
    if change == "selection":
        data[1] = ["different selection"]
    elif change == "provenance":
        lock = toml_io.loads(raw.decode())
        provenance = toml_io.require_table(toml_io.tool_nab_section(lock), "provenance")
        provenance["input-path"] = "other.toml"
        raw = toml_writer.dumps(lock).encode()
    elif change == "provenance-table":
        lock = toml_io.loads(raw.decode())
        lock["tool"] = {"nab": "not a table"}
        raw = toml_writer.dumps(lock).encode()
    elif change == "inputs":
        lock = toml_io.loads(raw.decode())
        provenance = toml_io.require_table(toml_io.tool_nab_section(lock), "provenance")
        validation = toml_io.require_table(provenance["validation"], "validation")
        validation["all-inputs-sha256"] = "stale"
        raw = toml_writer.dumps(lock).encode()
    elif change == "solver":
        data[0] = "different solver"
    elif change == "evidence":
        data[2] = {}
    elif change == "timestamp":
        raw = raw.replace(b"\ncreated-at =", b'\n"created-at" =')
    header = b"not valid JSON" if change == "header" else json.dumps(data).encode()
    invalid = header + b"\n" + raw
    result.write(invalid)
    target.unlink()

    assert run(args) == 0

    refreshed = result.read()
    assert refreshed is not None
    assert refreshed != invalid
    assert toml_io.load_path(target)["packages"] == packages


def test_reuse_checks_freshness_after_staging(
    warm_registry: WarmRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, _, args = warm_registry
    target.unlink()
    clock_after_expiry = SimpleNamespace(time=lambda: time.time() + 7200)
    monkeypatch.setattr(_registry_lock, "time", clock_after_expiry)

    with patch.object(
        _lock, "_resolved_lock_input", wraps=_lock._resolved_lock_input
    ) as solve:
        assert run(args) == 0
        solve.assert_called_once()


def test_capture_declines_identity_missing_from_the_import_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replay = _registry_lock.RegistryLockReplay(tmp_path, tmp_path / "pylock.toml", ())
    monkeypatch.setattr(_registry_lock, "_SOLVER_PACKAGES", ("absent_fixture_module",))

    with replay.capture() as evidence:
        assert not evidence.reusable


def test_capture_declines_a_resolve_with_warnings(tmp_path: Path) -> None:
    replay = _registry_lock.RegistryLockReplay(tmp_path, tmp_path / "pylock.toml", ())

    with replay.capture() as evidence:
        logging.getLogger(__name__).warning("fixture warning")

    assert not evidence.reusable


def test_registry_result_declines_code_changed_during_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "replay_fixture_package"
    package.mkdir()
    module = package / "__init__.py"
    module.write_text("VERSION = 1\n", encoding="utf-8")
    (package / "README.md").write_text("Fixture", encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(_registry_lock, "_SOLVER_PACKAGES", (package.name,))

    directory = tmp_path / "cache"
    target = tmp_path / "pylock.toml"
    cache = OnDiskCache(directory, "https://index.test/simple/")
    url = "https://index.test/demo.whl.metadata"
    cache.put_metadata("demo", url, "metadata")
    replay = _registry_lock.RegistryLockReplay(directory, target, ("highest",))

    with replay.capture() as evidence:
        assert cache.get_metadata("demo", url) == "metadata"
        module.write_text("VERSION = 2\n", encoding="utf-8")

    assert evidence.reusable
    replay.store(evidence, "written text", "one package")

    assert LockResultCache(directory, target).read() is None
    monkeypatch.setattr(_registry_lock, "_SOLVER_PACKAGES", ("absent_fixture_module",))
    replay.store(evidence, "written text", "one package")
    assert LockResultCache(directory, target).read() is None
