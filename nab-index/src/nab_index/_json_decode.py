"""Decode JSON from index responses and cache records."""

from __future__ import annotations

__lazy_modules__ = ("json",)

import json
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .simple.json_values import JsonValue

__all__ = ["decode_json", "json_array", "json_bool", "json_text"]


def decode_json(raw: bytes | str) -> JsonValue:
    """Raise ValueError for invalid JSON or excessive nesting."""
    try:
        # json.loads permits arbitrary hooks. We use only its built-in JSON types.
        value: JsonValue = json.loads(raw)  # ty: ignore[unsound-assignment]
    except ValueError as exc:
        msg = "not valid JSON"
        raise ValueError(msg) from exc
    except RecursionError as exc:
        msg = "nested too deeply to decode"
        raise ValueError(msg) from exc

    return value


def json_array(value: JsonValue) -> list[JsonValue]:
    """Read an array from a decoded JSON value."""
    if not isinstance(value, list):
        msg = "expected a list"
        raise TypeError(msg)

    return value


def json_bool(value: JsonValue) -> bool:
    """Read a JSON boolean."""
    if type(value) is not bool:
        msg = "expected a boolean"
        raise TypeError(msg)

    return value


def json_text(value: JsonValue) -> str:
    """Read a JSON string."""
    if type(value) is not str:
        msg = "expected text"
        raise TypeError(msg)

    return value
