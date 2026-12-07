"""Decode JSON from index responses and cache records."""

from __future__ import annotations

__lazy_modules__ = (
    "json",
    "typing",
)

import json
from typing import TypeAlias

__all__ = ["JsonValue", "decode_json", "json_array", "json_bool", "json_text"]

JsonValue: TypeAlias = (
    bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"] | None
)


def decode_json(raw: bytes | str) -> JsonValue:
    """Raise ValueError for invalid JSON or excessive nesting."""
    try:
        # The default decoder has no hooks that can construct other Python types.
        value: JsonValue = json.loads(raw)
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
