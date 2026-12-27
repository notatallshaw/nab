"""Read fields without interpreting the body of METADATA or PKG-INFO."""

from __future__ import annotations

from email.parser import Parser

import pytest

from nab_index.metadata import metadata_header_block, requires_python_header


@pytest.mark.parametrize(
    "separator",
    ["\n\n", "\r\n\r\n", "\r\r", "\n\r", "\n\r\n", "\r\r\n", "\r\n\n", "\r\n\r"],
)
@pytest.mark.parametrize("body", ["Description.\r\n", "First.\n\nSecond.\n"])
def test_metadata_stops_at_the_first_blank_line(separator: str, body: str) -> None:
    headers = "Name: foo\r\nVersion: 1.0" + separator

    assert metadata_header_block(headers + body) == headers


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_an_empty_header_block_keeps_only_its_line_ending(newline: str) -> None:
    text = newline + "Requires-Python: >=4"

    assert metadata_header_block(text) == newline
    assert requires_python_header(text) is None


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_document_without_a_blank_line_comes_back_whole(newline: str) -> None:
    text = newline.join(["Name: foo", "Version: 1.0", ""])

    assert metadata_header_block(text) is text


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_requires_python_keeps_the_first_folded_value(newline: str) -> None:
    text = newline.join(
        ["requires-Python:", "  >=3.10,", "  <4", "Requires-Python: >=5", "", "Readme"]
    )

    # Older Python versions retain the first line ending of a folded value.
    expected = Parser().parsestr(text, headersonly=True).get("Requires-Python")
    assert requires_python_header(text) == expected


def test_description_cannot_declare_python_support() -> None:
    assert requires_python_header("Name: example\n\nRequires-Python: >=4") is None


def test_undecodable_python_header_is_ignored() -> None:
    text = b"Requires-Python: \xff\n".decode("ascii", "surrogateescape")

    assert requires_python_header(text) is None
