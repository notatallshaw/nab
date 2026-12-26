"""Build the release distributions and prove that they install.

Builds an sdist and a wheel for every released distribution, installs every
sdist and the full wheel set into throwaway venvs, and checks package imports,
typing markers and artifact licenses. Building alone does not catch a broken sdist:
``build`` extracts one with a permissive tar filter, while ``pip install``
applies the data filter and rejects a link that points outside the archive. A
symlinked license drops out of the wheel silently.

Run through nox::

    nox -s dists
"""

from __future__ import annotations

import email
import tarfile
import tempfile
import zipfile
from pathlib import Path

from . import build_dists
from .build_dists import PACKAGES, install, run


def _find_links(dist_root: Path) -> list[str]:
    """Return --find-links args covering every built package directory.

    They point the nab-* cross-dependencies at the in-tree build rather than an
    older release on PyPI.
    """
    return [arg for name in PACKAGES for arg in ("--find-links", str(dist_root / name))]


def _dist_info(names: list[str]) -> str:
    """Return the .dist-info directory name within a wheel."""
    for name in names:
        top = name.split("/", 1)[0]
        if top.endswith(".dist-info"):
            return top
    msg = "wheel has no .dist-info directory"
    raise SystemExit(msg)


def _install_each_sdist(dist_root: Path, scratch: Path) -> None:
    """Install every sdist into its own venv, resolving siblings locally."""
    links = _find_links(dist_root)
    for package in PACKAGES:
        sdist = build_dists.sdist_file(dist_root, package)
        python = build_dists.create_install_env(scratch / f"sdist-{package}")
        install(python, *links, str(sdist))
        build_dists.check_installed(python, package)

        if package == "nab-resolver":
            test = build_dists.REPO_ROOT / "nab-resolver/tests/test_import_footprint.py"
            run([str(python), "-I", str(test), "--stdlib-only"])
        elif package == "nab-index":
            test = build_dists.REPO_ROOT / "nab-index/tests/test_standalone.py"
            run([str(python), "-I", str(test)])
            _check_index_backends(dist_root, python)
        elif package == "nab-provider":
            test = build_dists.REPO_ROOT / "nab-provider/tests/test_provider_imports.py"
            run([str(python), "-I", str(test)])
        elif package == "nab":
            _check_optional_backends(dist_root, python)


def _check_index_backends(dist_root: Path, python: Path) -> None:
    """Exercise the HTTPX adapters without the default CLI transport installed."""
    wheel = build_dists.wheel_file(dist_root, "nab-index")
    test = build_dists.REPO_ROOT / "nab-index/tests/http_backend_install_checks.py"
    extras = f"nab-index[httpx,httpx2] @ {wheel.as_uri()}"
    install(python, extras)
    run([str(python), "-I", str(test), "--with-http2", "--without-urllib3"])


def _check_optional_backends(dist_root: Path, python: Path) -> None:
    """Test the actual optional packages before and after selecting HTTP/2."""
    test = build_dists.REPO_ROOT / "nab-index/tests/http_backend_install_checks.py"
    installed = build_dists.REPO_ROOT / "tasks/check_installed.py"
    runner = str(python)
    install(python, "httpx", "httpx2")
    run([runner, "-I", str(installed), "--without-http2"])
    run([runner, "-I", str(test), "--without-http2"])

    wheel = build_dists.wheel_file(dist_root, "nab")
    install(python, f"nab[httpx2] @ {wheel.as_uri()}")
    run([runner, "-I", str(test), "--with-http2"])


def _check_solver_only(dist_root: Path, scratch: Path) -> None:
    """Run platform-neutral file selection without the Python version adapter."""
    python = build_dists.create_install_env(scratch / "solver-only")
    wheels = [
        str(build_dists.wheel_file(dist_root, package))
        for package in ("nab-resolver", "nab-candidates")
    ]
    # Packaging is a dependency of the PEP 440 adapter, outside this test's path.
    install(python, "--no-deps", *wheels)
    run(
        [str(python), "-E", "-s", "-m", "tests.test_solver_only"],
        cwd=build_dists.source_dir("nab-candidates"),
    )


def _check_wheel_license(wheel: Path) -> None:
    """Fail unless the wheel carries its LICENSE and records License-File."""
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        info = _dist_info(names)
        member = f"{info}/licenses/LICENSE"
        if member not in names:
            msg = f"{wheel.name}: wheel is missing {member}"
            raise SystemExit(msg)
        metadata = email.message_from_string(archive.read(f"{info}/METADATA").decode())
    if not metadata.get_all("License-File"):
        msg = f"{wheel.name}: METADATA has no License-File header"
        raise SystemExit(msg)


def _check_sdist_license(sdist: Path) -> None:
    """Fail unless the sdist roots a regular-file LICENSE (never a symlink)."""
    root = sdist.name[: -len(".tar.gz")]
    member_name = f"{root}/LICENSE"
    with tarfile.open(sdist) as archive:
        try:
            member = archive.getmember(member_name)
        except KeyError:
            msg = f"{sdist.name}: sdist is missing {member_name}"
            raise SystemExit(msg) from None
        if not member.isreg():
            msg = (
                f"{sdist.name}: {member_name} is not a regular file "
                f"(tar type {member.type!r}); a dangling symlink here fails "
                f"pip's install-time extraction"
            )
            raise SystemExit(msg)


def main() -> None:
    """Build every distribution, then install and check each artifact."""
    source_date_epoch = build_dists.source_date_epoch()
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        dist_root = workdir / "dist"
        build_dists.build_all(dist_root, source_date_epoch)

        _install_each_sdist(dist_root, workdir)
        build_dists.smoke_test(dist_root)
        _check_solver_only(dist_root, workdir)

        for package in PACKAGES:
            _check_wheel_license(build_dists.wheel_file(dist_root, package))
            _check_sdist_license(build_dists.sdist_file(dist_root, package))
        build_dists.report_sizes(dist_root)

    print("dists built, installed from sdists and wheels, and license-checked.")


if __name__ == "__main__":
    main()
