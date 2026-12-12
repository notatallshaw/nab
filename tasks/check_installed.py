"""Check public imports, typing markers and the CLI in installed distributions."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from importlib import import_module
from importlib.resources import files
from importlib.util import find_spec
from pathlib import Path
from pkgutil import walk_packages

_HTTP_MODULES = {
    "nab_index.http._httpx",
    "nab_index.http._retry",
    "nab_index.http.urllib3",
    "nab_index.urllib3_async_transport",
}
_OPTIONAL_HTTP_MODULES = {"nab_index.http.httpx", "nab_index.http.httpx2"}


def _check_missing_http_backends(*, without_http2: bool = False) -> None:
    """Exercise the CLI with absent backends or missing HTTP/2 support."""
    with tempfile.TemporaryDirectory() as temporary:
        project = Path(temporary)
        (project / "pyproject.toml").write_text(
            '[project]\nname = "example"\nversion = "1"\ndependencies = []\n',
            encoding="utf-8",
        )
        for backend in ("httpx", "httpx2"):
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-m",
                    "nab",
                    "--no-progress",
                    "lock",
                    "--offline",
                    "--no-cache",
                    "--http-backend",
                    backend,
                ],
                cwd=project,
                capture_output=True,
                text=True,
                check=False,
            )
            reason = (
                f"{backend} is installed without HTTP/2 support"
                if without_http2
                else f"{backend} is not installed"
            )
            hint = f"install 'nab[{backend}]' in the environment that runs Nab"
            if (
                result.returncode != 1
                or reason not in result.stderr
                or hint not in result.stderr
            ):
                msg = (
                    f"expected guidance for missing {backend}, got status "
                    f"{result.returncode}\n{result.stderr}"
                )
                raise SystemExit(msg)


def _check_base_dependencies(package: str) -> None:
    """Reject an HTTP stack in a standalone client or provider install."""
    excluded = ["truststore", "urllib3", "httpx", "httpx2"]
    if package == "nab-index":
        excluded.extend(
            ("nab_provider", "nab_candidates", "nab_resolver", "nab_markersets")
        )

    for dependency in excluded:
        if find_spec(dependency) is not None:
            msg = f"standalone {package} pulled in {dependency}"
            raise SystemExit(msg)


def main(packages: list[str]) -> None:
    """Check installed packages and exercise the CLI once per installation."""
    if "nab" in packages and find_spec("typing_extensions") is not None:
        msg = "The default Nab installation pulled in typing_extensions"
        raise SystemExit(msg)

    skipped = _OPTIONAL_HTTP_MODULES
    if packages in (["nab-index"], ["nab-provider"]):
        _check_base_dependencies(packages[0])
        skipped = skipped | _HTTP_MODULES

    for package in packages:
        module = package.replace("-", "_")
        if not files(module).joinpath("py.typed").is_file():
            msg = f"{package}: installed package is missing {module}/py.typed"
            raise SystemExit(msg)

        installed = import_module(module)
        for member in walk_packages(installed.__path__, module + "."):
            if member.name not in skipped:
                import_module(member.name)

    if "nab" in packages:
        _check_missing_http_backends()


if __name__ == "__main__":
    if sys.argv[1:] == ["--without-http2"]:
        _check_missing_http_backends(without_http2=True)
    else:
        main(sys.argv[1:])
