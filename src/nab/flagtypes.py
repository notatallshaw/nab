"""Choice types shared by command signatures and option rows."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from typing import Protocol

    class EnumValue(Protocol):
        """A named choice whose value is a string."""

        @property
        def value(self) -> str:
            """Return the string used in command and configuration values."""
            ...


CacheAction = Literal["dir", "verify", "clear"]
CacheKind = Literal[
    "all",
    "simple",
    "metadata",
    "build-metadata",
    "build-wheels",
    "sdist",
    "dependency-inputs",
    "vcs",
    "archive",
]
ConfigAction = Literal["list", "get", "explain"]
HttpBackend = Literal["urllib3", "httpx", "httpx2"]
LockPolicyFlag = Literal["resolve", "prefer-existing", "reuse"]
LockFormat = Literal[
    "pylock", "pdm", "poetry", "uv", "requirements", "requirements-without-hashes"
]
ResolutionFlag = Literal["highest", "lowest", "lowest-direct"]
ModeFlag = Literal["specific", "universal"]
DistPolicyFlag = Literal[
    "wheel-only",
    "wheel-or-sdist",
    "sdist-if-needed",
    "sdist-only",
]
MetadataPolicyFlag = Literal["match-artifact", "prefer-wheel"]
BuildPolicyFlag = Literal["never", "build-local", "build-remote"]
DecisionOrderFlag = Literal["arrival", "stable"]
MatrixOrderFlag = Literal["asc", "desc"]
ImplementationFlag = Literal["cpython", "pypy", "graalpy"]
