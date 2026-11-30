"""Stored PEP 517 metadata for repeatable source builds."""

from __future__ import annotations

__lazy_modules__ = ("json", "packaging.utils", "pathlib", "sysconfig")

import json
import sys
import sysconfig
from pathlib import Path
from typing import TYPE_CHECKING

from packaging.utils import canonicalize_name

if TYPE_CHECKING:
    from packaging.version import Version

    from nab_index.cache import OnDiskCache
    from nab_provider.metadata import WheelMetadata


class BuildMetadataEntry:
    """Validated backend output for a source and host interpreter."""

    def __init__(
        self,
        cache: OnDiskCache,
        package: str,
        identity: tuple[str | tuple[str, str], ...],
        *,
        version: Version | None = None,
    ) -> None:
        self.cache = cache
        self.package = canonicalize_name(package)
        self.version = version
        self.key = json.dumps(
            [
                *identity,
                sys.implementation.name,
                sys.version,
                sysconfig.get_platform(),
                sysconfig.get_config_var("SOABI"),
            ]
        )

    def read(self) -> WheelMetadata | None:
        """Read the same backend fields as a fresh build."""
        text = self.cache.get_built_metadata(self.package, self.key)
        if text is None:
            return None

        # Import the PEP 517 frontend only when reading backend output.
        from .runner import parse_backend_metadata

        return parse_backend_metadata(text, Path("METADATA"))

    def store(self, metadata: WheelMetadata, text: str) -> None:
        """Keep the original marker syntax from a build of the requested release."""
        if canonicalize_name(metadata.name) == self.package and (
            self.version is None or metadata.version == self.version
        ):
            self.cache.put_built_metadata(self.package, self.key, text)
