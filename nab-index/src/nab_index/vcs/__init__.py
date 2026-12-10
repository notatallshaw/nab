"""Materialize source trees for requests admitted by the provider."""

__lazy_modules__ = ("nab_index.vcs._checkout",)

from ._checkout import prepare_clone

__all__ = ["prepare_clone"]
