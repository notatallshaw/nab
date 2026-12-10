"""A root backend that leaves a marker if importing it is attempted."""

from pathlib import Path

Path(__file__).with_name("backend-ran").write_text("backend imported", encoding="utf-8")


def prepare_metadata_for_build_wheel(
    metadata_directory: str, _config_settings: object = None
) -> str:
    """Supply the dependency that the root project declares dynamic."""
    target = Path(metadata_directory) / "example-1.dist-info"
    target.mkdir()
    (target / "METADATA").write_text(
        "Metadata-Version: 2.4\nName: example\nVersion: 1\nRequires-Dist: a\n",
        encoding="utf-8",
    )
    return target.name
