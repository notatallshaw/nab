"""Cut a lockstep release of the nab workspace packages.

``make X.Y.Z`` branches off main, writes two commits (the release version, then a
return to development), tags the release commit, and pushes the branch and tag.
You open the PR from that branch yourself. Publishing happens later: merge the PR
with a merge commit, then publish the tag's release in the GitHub UI to trigger
the publish workflow. ``check``, which that workflow runs before it builds,
verifies the tag matches the manifests.

Run through hatch::

    hatch run release:make 0.0.3
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import tomlkit
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from typing import TypedDict

    _Project = TypedDict(
        "_Project",
        {"dependencies": list[str], "optional-dependencies": dict[str, list[str]]},
        total=False,
    )

REPO_ROOT = Path(__file__).resolve().parent.parent

# Every distribution except the umbrella, which builds from the repo root.
WORKSPACE_PACKAGES = (
    "nab-resolver",
    "nab-markersets",
    "nab-candidates",
    "nab-provider",
    "nab-project",
    "nab-index",
)
_WORKSPACE = {canonicalize_name(name) for name in WORKSPACE_PACKAGES}

PYPROJECT_PATHS = (
    REPO_ROOT / "pyproject.toml",
    *(REPO_ROOT / name / "pyproject.toml" for name in WORKSPACE_PACKAGES),
)

# Modules holding the version as a literal, so no package looks its own up at
# import time. Each is written whole, so nothing else belongs in one.
VERSION_LITERAL_PATHS = (
    REPO_ROOT / "src" / "nab" / "_version.py",
    REPO_ROOT / "nab-index" / "src" / "nab_index" / "_version.py",
)


def cross_pin(version: str) -> str:
    """Return the cross-pin specifier for a workspace dependency."""
    return f"=={version}"


def is_dev_version(version: str) -> bool:
    """Return whether the version is a PEP 440 development release."""
    try:
        return Version(version).is_devrelease
    except InvalidVersion:
        return False


def normalized_release_version(version: str) -> str:
    """Return a public release version in the form used by distribution filenames."""
    try:
        parsed = Version(version)
    except InvalidVersion as exc:
        msg = f"{version!r} is not a valid version"
        raise SystemExit(msg) from exc
    if parsed.is_devrelease or parsed.local is not None:
        msg = f"{version!r} is not a public release version"
        raise SystemExit(msg)
    return str(parsed)


def next_dev_version(release: str) -> str:
    """Return the development version after a release, bumping the last component."""
    version = Version(release)
    bumped = (*version.release[:-1], version.release[-1] + 1)
    return str(
        version.__replace__(release=bumped, dev=0, pre=None, post=None, local=None)
    )


def _rewrite_requirement(dependency: str, version: str) -> str:
    """Rewrite a workspace cross-pin to ``==version``; leave others unchanged."""
    requirement = Requirement(dependency)
    if canonicalize_name(requirement.name) not in _WORKSPACE:
        return dependency
    requirement.specifier = SpecifierSet(cross_pin(version))
    requirement.url = None
    return str(requirement)


def _version_module(version: str) -> str:
    """Return the whole text of a ``_version.py`` holding ``version``.

    The version is normalized, so the literal matches what the build backend
    writes into the distribution's metadata.
    """
    return (
        '"""The lockstep workspace version, written by ``tasks/release.py``."""\n'
        "\n"
        f'__version__ = "{Version(version)}"\n'
    )


def _dependency_arrays(project: _Project) -> Iterator[list[str]]:
    """Yield the editable dependency arrays in a workspace manifest."""
    if "dependencies" in project:
        yield project["dependencies"]
    if "optional-dependencies" in project:
        yield from project["optional-dependencies"].values()


def apply_version(version: str) -> None:
    """Write the version everywhere it is spelled, rewriting workspace cross-pins."""
    for path in PYPROJECT_PATHS:
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
        document["project"]["version"] = version
        for array in _dependency_arrays(document["project"]):
            for index, dependency in enumerate(array):
                array[index] = _rewrite_requirement(dependency, version)
        path.write_text(tomlkit.dumps(document), encoding="utf-8")

    for path in VERSION_LITERAL_PATHS:
        path.write_text(_version_module(version), encoding="utf-8")


def read_current_version() -> str:
    """Return the lockstep version, requiring every package to agree."""
    versions: set[str] = set()
    for path in PYPROJECT_PATHS:
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
        versions.add(str(document["project"]["version"]))
    if len(versions) != 1:
        msg = f"workspace versions are not in lockstep: {sorted(versions)}"
        raise ValueError(msg)
    return versions.pop()


def check_release(tag: str) -> None:
    """Verify the working tree is a clean release matching ``tag``.

    The ``vX.Y.Z`` tag has to match every package version, that version must
    be a public release version, every cross-pin has to be exactly ``==X.Y.Z``, and
    every version literal has to hold it.
    """
    if not tag.startswith("v"):
        msg = f"release tag {tag!r} must start with 'v'"
        raise SystemExit(msg)

    expected = tag[1:]
    version = read_current_version()
    if version != expected:
        msg = f"tag {tag!r} does not match package version {version!r}"
        raise SystemExit(msg)

    normalized_release_version(version)
    wanted = cross_pin(version)
    for path in PYPROJECT_PATHS:
        document = tomlkit.parse(path.read_text(encoding="utf-8"))
        for array in _dependency_arrays(document["project"]):
            for dependency in array:
                requirement = Requirement(dependency)
                specifier = str(requirement.specifier)
                if (
                    canonicalize_name(requirement.name) in _WORKSPACE
                    and specifier != wanted
                ):
                    msg = (
                        f"{path}: {requirement.name} is pinned "
                        f"{specifier!r}, expected {wanted!r}"
                    )
                    raise SystemExit(msg)

    wanted_module = _version_module(version)
    for path in VERSION_LITERAL_PATHS:
        if path.read_text(encoding="utf-8") != wanted_module:
            msg = f"{path}: version literal does not hold {version!r}"
            raise SystemExit(msg)

    print(f"{tag}: all packages at {version}, cross-pins and literals agree.")


def _plan(
    release: str, current: str, next_dev: str | None
) -> tuple[str, str, str, str]:
    """Validate inputs and return ``(release, dev, branch, tag)``."""
    normalized_release_version(release)
    if not is_dev_version(current):
        msg = f"current version is {current!r}, expected a .dev version"
        raise SystemExit(msg)
    dev = next_dev or next_dev_version(release)
    if not is_dev_version(dev):
        msg = f"{dev!r} is not a dev version"
        raise SystemExit(msg)
    return release, dev, f"release/{release}", f"v{release}"


def _require_tools(*tools: str) -> None:
    """Exit early if any required external tool is missing from PATH."""
    missing = [tool for tool in tools if shutil.which(tool) is None]
    if missing:
        msg = f"required tools not found on PATH: {', '.join(missing)}"
        raise SystemExit(msg)


def _run(program: str, *args: str) -> str:
    """Run a command in the repo root, exiting cleanly on failure."""
    try:
        result = subprocess.run(
            [program, *args],
            check=True,
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
        )
    except FileNotFoundError:
        msg = f"command not found: {program}"
        raise SystemExit(msg) from None
    except subprocess.CalledProcessError as error:
        details = (error.stderr or error.stdout or "").strip()
        msg = f"command failed ({program} {' '.join(args)}):\n{details}"
        raise SystemExit(msg) from error
    return result.stdout.strip()


def _github_slug(remote_url: str) -> str | None:
    """Return ``owner/repo`` from a GitHub remote URL, or None if not GitHub."""
    if "://" not in remote_url:
        # Git also accepts SSH remotes written as git@host:owner/repo.
        host, separator, path = remote_url.partition(":")
        if not separator:
            return None
        remote_url = f"ssh://{host}/{path.lstrip('/')}"

    try:
        remote = urlsplit(remote_url)
    except ValueError:
        return None

    if remote.scheme == "file" or remote.hostname not in {
        "github.com",
        "ssh.github.com",
    }:
        return None

    slug = remote.path.strip("/").removesuffix(".git")
    owner, _, repo = slug.partition("/")
    return slug if owner and repo and "/" not in repo else None


def _pr_url(branch: str) -> str | None:
    """Return the create-PR URL when the branch was pushed to GitHub."""
    slug = _github_slug(_run("git", "remote", "get-url", "--push", "origin"))
    if slug is None:
        return None
    return f"https://github.com/{slug}/pull/new/{branch}"


def _make(release: str, next_dev: str | None, *, assume_yes: bool, push: bool) -> None:
    """Make the release branch: two commits, the tag, and push it."""
    _require_tools("git")
    if _run("git", "rev-parse", "--abbrev-ref", "HEAD") != "main":
        msg = "releases are cut from main"
        raise SystemExit(msg)
    if _run("git", "status", "--porcelain"):
        msg = "working tree is not clean"
        raise SystemExit(msg)
    current = read_current_version()
    release, dev, branch, tag = _plan(release, current, next_dev)
    if _run("git", "tag", "--list", tag):
        msg = f"tag {tag} already exists; delete it to redo"
        raise SystemExit(msg)

    print(f"Release {release} on {branch}, tag {tag}, then main to {dev}.")
    if not assume_yes and input("Proceed? [y/N] ").strip().lower() != "y":
        msg = "aborted"
        raise SystemExit(msg)

    _run("git", "switch", "--create", branch)
    apply_version(release)
    _run("git", "add", "--all")
    _run("git", "commit", "--message", f"Release {release}")
    _run("git", "tag", "--annotate", tag, "--message", tag)
    apply_version(dev)
    _run("git", "add", "--all")
    _run("git", "commit", "--message", "Back to development")

    if push:
        _run(
            "git",
            "push",
            "--atomic",
            "--set-upstream",
            "origin",
            f"refs/heads/{branch}",
            f"refs/tags/{tag}",
        )
    _run("git", "switch", "main")

    if not push:
        print(f"Built {branch} and {tag} locally (not pushed).")
        return
    location = _pr_url(branch) or f"branch {branch}"
    print(f"Pushed {branch} and {tag}.")
    print(f"Open a PR into main ({location}); merge with a merge commit, not squash.")


def _build_parser() -> argparse.ArgumentParser:
    """Return the parser for the ``make`` and ``check`` subcommands.

    Each summary is passed as both ``help`` and ``description``, so it reads the
    same in the top-level listing and in the subcommand's own ``--help``.
    """
    parser = argparse.ArgumentParser(prog="release", allow_abbrev=False)
    subcommands = parser.add_subparsers(dest="command", required=True)

    make_summary = "Branch, bump, tag, and push a release, then open the PR yourself."
    make = subcommands.add_parser(
        "make", help=make_summary, description=make_summary, allow_abbrev=False
    )
    make.add_argument("version", help="Version to release, for example 0.0.3.")
    make.add_argument("--next-dev", help="Development version to return main to.")
    make.add_argument("--yes", action="store_true", help="Skip the confirmation.")
    make.add_argument(
        "--no-push", action="store_true", help="Build the branch and tag locally."
    )

    check_summary = (
        "Verify the working tree matches a release tag (run by the publish workflow)."
    )
    check = subcommands.add_parser(
        "check", help=check_summary, description=check_summary, allow_abbrev=False
    )
    check.add_argument("tag", help="Release tag to verify, for example v0.0.3.")

    return parser


def main(argv: Sequence[str] | None = None) -> None:
    """Run the subcommand named in ``argv``, or in ``sys.argv`` when it is None."""
    arguments = _build_parser().parse_args(argv)
    if arguments.command == "make":
        _make(
            arguments.version,
            arguments.next_dev,
            assume_yes=arguments.yes,
            push=not arguments.no_push,
        )
    else:
        check_release(arguments.tag)


if __name__ == "__main__":
    main()
