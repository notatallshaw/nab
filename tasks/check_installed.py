"""Check public imports, typing markers and the CLI in installed distributions."""

from __future__ import annotations

import subprocess
import sys
import tempfile
from importlib import import_module
from importlib.resources import files
from pathlib import Path


def _check_missing_http_backends() -> None:
    """Check the diagnostic in an installation with only the default backend."""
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
                    "--no-cache",
                    "--http-backend",
                    backend,
                ],
                cwd=project,
                capture_output=True,
                text=True,
                check=False,
            )
            hint = f"install 'nab[{backend}]' in the environment that runs Nab"
            if (
                result.returncode != 1
                or f"{backend} is not installed" not in result.stderr
                or hint not in result.stderr
            ):
                msg = (
                    f"expected guidance for missing {backend}, got status "
                    f"{result.returncode}\n{result.stderr}"
                )
                raise SystemExit(msg)


def main(packages: list[str]) -> None:
    """Check installed packages and exercise the CLI once per installation."""
    for package in packages:
        module = package.replace("-", "_")
        if not files(module).joinpath("py.typed").is_file():
            msg = f"{package}: installed package is missing {module}/py.typed"
            raise SystemExit(msg)

        # The marker package root alone does not load the selected packaging backend.
        if package == "nab-markersets":
            import_module("nab_markersets.markersets")

    if "nab" in packages:
        _check_missing_http_backends()


if __name__ == "__main__":
    main(sys.argv[1:])
