"""Preserve native rendering of supported stateful mapping and record inputs."""

from __future__ import annotations

from itertools import cycle
from typing import TYPE_CHECKING, TypeVar
from unittest.mock import Mock, patch

import pytest
from packaging.markers import Marker

from nab_project import toml_io, toml_writer
from nab_project.lockfile import pylock
from nab_project.lockfile.model import IndexPin, LockInput, PinShape, TargetLock
from nab_provider.targets.model import ResolveTarget
from nab_provider.targets.selectors import environment_declaration
from nab_provider.targets.tags import PlatformSpec

from ..lock_artifacts import make_wheel_artifact

if TYPE_CHECKING:
    from collections.abc import Mapping, ValuesView
    from pathlib import Path

_LockRecord = TypeVar("_LockRecord")


class _Records(dict[str, _LockRecord]):
    """A dictionary whose values method can be replaced on just one instance."""


def _changing_records(
    monkeypatch: pytest.MonkeyPatch,
    first: Mapping[str, _LockRecord],
    second: Mapping[str, _LockRecord],
) -> Mapping[str, _LockRecord]:
    """Give the second values lookup different records without changing the keys."""
    records = _Records(first)
    calls = 0

    def values() -> ValuesView[_LockRecord]:
        nonlocal calls
        calls += 1
        if calls == 2:
            records.update(second)
        return dict.values(records)

    monkeypatch.setattr(records, "values", values)
    return records


class _CustomTarget(TargetLock):
    __slots__ = ()


class _CustomInput(LockInput):
    __slots__ = ()


def _target() -> ResolveTarget:
    return ResolveTarget.for_declared(
        python_version="3.12", spec=PlatformSpec("linux_x86_64")
    )


def _pins(version: str) -> dict[str, PinShape]:
    return {
        "demo": IndexPin(
            "demo",
            version,
            "https://example.invalid/",
            wheels=(make_wheel_artifact("demo", version),),
        )
    }


def _input(target: ResolveTarget, locks: Mapping[str, TargetLock]) -> LockInput:
    return LockInput(
        targets=locks,
        environments=[Marker(environment_declaration(target, []))],
    )


def _native_first_text(target: ResolveTarget, lock_dir: Path) -> str:
    value = _input(target, {target.label: TargetLock(target, _pins("1.0"))})
    return toml_writer.dumps(pylock.build_pylock(value, lock_dir=lock_dir).to_dict())


def test_custom_pin_mapping_keeps_native_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target()
    pins = _changing_records(monkeypatch, _pins("1.0"), _pins("2.0"))
    value = _input(target, {target.label: TargetLock(target, pins)})

    assert toml_io.loads(pylock.render_lock(value, lock_dir=tmp_path)) == toml_io.loads(
        _native_first_text(target, tmp_path)
    )


def test_custom_target_mapping_keeps_native_pins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target()
    locks = _changing_records(
        monkeypatch,
        {target.label: TargetLock(target, _pins("1.0"))},
        {target.label: TargetLock(target, _pins("2.0"))},
    )

    assert toml_io.loads(
        pylock.render_lock(_input(target, locks), lock_dir=tmp_path)
    ) == toml_io.loads(_native_first_text(target, tmp_path))


@pytest.mark.parametrize("field", ["pins", "targets"])
def test_custom_record_keeps_native_property_reads(tmp_path: Path, field: str) -> None:
    target = _target()
    first, second = _pins("1.0"), _pins("2.0")
    if field == "pins":
        record = _CustomTarget
        value = _input(target, {target.label: _CustomTarget(target, first)})
        reads = Mock(side_effect=cycle((first, second)))
    else:
        record = _CustomInput
        locks = {target.label: TargetLock(target, first)}
        alternate = {target.label: TargetLock(target, second)}
        value = _CustomInput(
            targets=locks, environments=[Marker(environment_declaration(target, []))]
        )
        reads = Mock(side_effect=cycle((locks, alternate)))

    # Reconstructing the record writes the field. Only reads advance the version.
    with patch.object(record, field, property(reads, Mock()), create=True):
        rendered = pylock.render_lock(value, lock_dir=tmp_path)

    assert toml_io.loads(rendered) == toml_io.loads(
        _native_first_text(target, tmp_path)
    )
