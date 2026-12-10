"""PEP 517 fixture that emits exactly the supplied metadata bytes."""

from pathlib import Path


def prepare_metadata_for_build_wheel(
    metadata_directory: str, _config_settings: object = None
) -> str:
    """Create the metadata directory, optionally with a METADATA file."""
    target = Path(metadata_directory) / "custom-1.0.dist-info"
    target.mkdir()
    body = Path(__file__).with_name("metadata-payload")
    if body.is_file():
        (target / "METADATA").write_bytes(body.read_bytes())
    return target.name
