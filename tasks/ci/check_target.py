"""Compare a declared target with the interpreter that will consume its wheels."""

from __future__ import annotations

import platform
import sys
from pathlib import Path

from packaging.markers import default_environment
from packaging.tags import sys_tags

# Exercise this checkout without installing the development lock on each runtime.
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(path) for path in ROOT.glob("nab-*/src")]

from nab_provider.targets.model import ResolveTarget  # noqa: E402
from nab_provider.targets.tags import PlatformSpec  # noqa: E402


def main(platform_id: str, implementation: str) -> None:
    """Check marker identity and the complete wheel preference order."""
    host = default_environment()
    tags = tuple(sys_tags())
    libc = macos = None
    pypy_abi = graalpy_abi = None

    if sys.platform == "linux":
        # GraalPy's platform.libc_ver() can describe the executable's build
        # requirement. Read the deployment version seen by the installer.
        newest = next(
            tag.platform for tag in tags if tag.platform.startswith("manylinux_")
        )
        _, major, minor, _ = newest.split("_", 3)
        libc = (int(major), int(minor))
    elif sys.platform == "darwin":
        major, minor, *_ = platform.mac_ver()[0].split(".")
        macos = (int(major), int(minor))

    if implementation == "pypy":
        pypy_abi = tags[0].abi.split("_")[1]
    elif implementation == "graalpy":
        graalpy_abi = tags[0].abi.split("_")[0]

    spec = PlatformSpec(
        platform_id,
        runs_on_libc=libc,
        runs_on_macos=macos,
        pypy_abi=pypy_abi,
        graalpy_abi=graalpy_abi,
    )
    target = ResolveTarget.for_declared(
        python_version=host["python_version"],
        python_full_version=host["python_full_version"],
        implementation=implementation,
        spec=spec,
    )

    markers = dict(host)
    for key in (
        "implementation_name",
        "platform_python_implementation",
        "platform_machine",
        "platform_system",
        "sys_platform",
        "os_name",
    ):
        value = target.marker_env[key]
        if value != markers[key]:
            msg = f"{target.label} sets {key} to {value}, expected {markers[key]}"
            raise ValueError(msg)

    for expected, actual in zip(tags, target.tags.ordered, strict=True):
        if actual != expected:
            msg = f"{target.label} produced {actual}, expected {expected}"
            raise ValueError(msg)

    print(f"{target.label} matched {len(tags)} tags starting with {tags[0]}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
