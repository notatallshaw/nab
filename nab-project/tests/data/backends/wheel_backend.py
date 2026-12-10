"""Build a fixture wheel through a backend without a metadata hook."""

from pathlib import Path
from shutil import copyfile


def build_wheel(
    wheel_directory: str,
    _config_settings: object = None,
    _metadata_directory: str | None = None,
) -> str:
    """Copy the wheel prepared by the test into the build output directory."""
    (wheel,) = Path.cwd().glob("*.whl")
    copyfile(wheel, Path(wheel_directory) / wheel.name)
    return wheel.name
