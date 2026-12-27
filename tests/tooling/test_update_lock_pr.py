"""The lock updater preserves signatures and refuses raced or failed updates."""

from __future__ import annotations

import base64
import json
import subprocess
from pathlib import Path

import pytest
from tasks import update_lock_pr

LOCK = b"""lock-version="1.0"
created-by="nab"
[[packages]]
name="setuptools"
version="81.0.0"
[tool.nab]
created-at=2026-11-01T00:00:00Z
command-line=["nab", "lock"]
[tool.nab.validation]
version=1
all-inputs-sha256="inputs"
contents-sha256="contents"
"""


def test_failed_command_shows_its_error(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    missing = "unwritten-lock.toml"
    with pytest.raises(subprocess.CalledProcessError) as failure:
        update_lock_pr.run(tmp_path, "git", "hash-object", missing)

    assert failure.value.cmd == ("git", "hash-object", missing)
    assert missing in capfd.readouterr().err


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"81.0.0", b"82.0.1"),
        (b"inputs", b"other-inputs"),
        (b"contents", b"other-contents"),
        (b'created-by="nab"', b'created-by="other"'),
    ],
)
def test_content_and_validation_changes_are_not_ignored(
    before: bytes,
    after: bytes,
) -> None:
    assert not update_lock_pr.same_lock(LOCK, LOCK.replace(before, after))


def test_only_refresh_provenance_is_ignored() -> None:
    after = LOCK.replace(b"2026-11-01", b"2026-11-08").replace(
        b'["nab", "lock"]',
        b'["nab", "lock", "--upgrade"]',
    )

    assert update_lock_pr.same_lock(LOCK, after)


@pytest.mark.parametrize(
    ("existing", "changed_path"),
    [
        (False, "pylock.dev.toml"),
        (True, ".github/requirements/native-locks/pylock.poetry.toml"),
    ],
)
@pytest.mark.parametrize("failure", [None, "lookup", "commit", "verification", "push"])
def test_publication_handles_existing_prs_and_external_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing: bool,
    changed_path: str,
    failure: str | None,
) -> None:
    commands: list[tuple[str, ...]] = []
    changed = LOCK.replace(b"81.0.0", b"82.0.1")
    for name in update_lock_pr.LOCKS:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(changed if name == changed_path else LOCK)

    def invoke(
        command: tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        """Answer only the Git and GitHub subprocess boundary."""
        assert kwargs["cwd"] == tmp_path
        assert kwargs["check"] is True
        commands.append(command)
        output = ""
        if command[:2] == ("git", "show"):
            output = LOCK.decode()
        elif command[:2] == ("git", "ls-remote"):
            output = "old-head\trefs/heads/ci/update-locks" if existing else ""
        elif command[:3] == ("gh", "pr", "list"):
            if failure == "lookup":
                raise subprocess.CalledProcessError(1, command)
            output = "123" if existing else ""
        elif command[:2] == ("git", "rev-parse"):
            output = "base-head"
        elif "graphql" in command:
            if failure == "commit":
                raise subprocess.CalledProcessError(1, command)

            payload = kwargs["input"]
            assert isinstance(payload, str)
            request = json.loads(payload)["variables"]["input"]
            assert request["expectedHeadOid"] == "base-head"
            assert request["fileChanges"]["additions"] == [
                {
                    "path": changed_path,
                    "contents": base64.b64encode(changed).decode(),
                }
            ]
            output = "signed-head"
        elif ".commit.verification" in " ".join(command):
            output = "false unsigned" if failure == "verification" else "true valid"
        elif "push" in command:
            expected = "old-head" if existing else ""
            assert (
                f"--force-with-lease=refs/heads/ci/update-locks:{expected}" in command
            )
            assert command[-1] == "signed-head:refs/heads/ci/update-locks"
            if failure == "push":
                raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, stdout=output)

    monkeypatch.setattr(subprocess, "run", invoke)

    if failure is not None:
        with pytest.raises((subprocess.CalledProcessError, ValueError)):
            update_lock_pr.publish(tmp_path, "owner/repo")
    else:
        assert update_lock_pr.publish(tmp_path, "owner/repo")

    assert any("DELETE" in command for command in commands) == (failure != "lookup")
    assert any(command[:3] == ("gh", "pr", "create") for command in commands) == (
        failure is None and not existing
    )
    if failure in ("lookup", "commit", "verification"):
        assert not any("push" in command for command in commands)


def test_unchanged_locks_do_not_touch_github(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in update_lock_pr.LOCKS:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(LOCK.replace(b"2026-11-01", b"2026-11-08"))

    def invoke(
        command: tuple[str, ...],
        **kwargs: object,
    ) -> subprocess.CompletedProcess[str]:
        assert command[:2] == ("git", "show")
        return subprocess.CompletedProcess(command, 0, stdout=LOCK.decode())

    monkeypatch.setattr(subprocess, "run", invoke)

    assert not update_lock_pr.publish(tmp_path, "owner/repo")
