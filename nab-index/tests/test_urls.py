"""Credential-free URL forms retain their source identity."""

import pytest

from nab_index.http._wire import request_failure
from nab_index.urls import strip_userinfo, url_for_diagnostic


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://Example.com:443/simple?a=1#part",
            "https://Example.com:443/simple?a=1#part",
        ),
        (
            "https://user:password@Example.com:443/simple?a=1#part",
            "https://Example.com:443/simple?a=1#part",
        ),
        ("https://token@example.com/simple/", "https://example.com/simple/"),
        ("ssh://git@example.com/repository", "ssh://git@example.com/repository"),
        (
            "git+ssh://git:password@example.com/repository",
            "git+ssh://git@example.com/repository",
        ),
        ("https://user:p%40ss@[::1]:8080/simple/", "https://[::1]:8080/simple/"),
    ],
)
def test_url_identity_without_credentials(url: str, expected: str) -> None:
    assert strip_userinfo(url) == expected


def test_diagnostic_hides_an_unparseable_credentialed_url() -> None:
    assert url_for_diagnostic("https://name:secret@[invalid/") == "<invalid URL>"


def test_request_failure_hides_credentials_in_both_url_fields() -> None:
    url = "https://name:secret@example.com/simple/"
    error = request_failure(url, ValueError(f"cannot parse {url}"))

    assert str(error) == (
        "GET https://example.com/simple/ failed: cannot parse https://example.com/simple/"
    )
