"""Errors reported while reading and combining CLI settings."""

from nab_provider.errors import ConfigError


class SourceConfigError(ConfigError):
    """A configuration source supplied an invalid or disallowed value."""


class CliTableError(SourceConfigError):
    """A CLI table-key override that omits the ``config error:`` prefix."""
