"""Malformed bodies fail; malformed entries leave usable neighbors intact."""

from __future__ import annotations

import pytest

from nab_index.errors import (
    HttpError,
    IndexAccessError,
    MalformedSimpleResponseError,
)
from nab_index.simple._records import parse_files
from nab_index.simple.files import SdistFile, WheelFile
from nab_index.simple.json_values import JsonValue
from nab_index.simple.snapshot import ListingSnapshot

INDEX = "https://example.com/"


class _CallableFiles(list[WheelFile | SdistFile]):
    def __call__(self) -> list[WheelFile | SdistFile]:
        pytest.fail("the listing is already decoded")


def test_a_callable_list_is_already_decoded() -> None:
    files = _CallableFiles()
    snapshot = ListingSnapshot(files)

    assert snapshot.loaded_files() is files
    assert snapshot.complete() is files


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(["foo"], id="array-body"),
        pytest.param("oops", id="string-body"),
        pytest.param({}, id="missing-files"),
        pytest.param({"files": "oops"}, id="string-files"),
        pytest.param({"files": {"a": 1}}, id="object-files"),
    ],
)
def test_malformed_body_raises_index_error(body: JsonValue) -> None:
    with pytest.raises(
        MalformedSimpleResponseError, match="malformed Simple-API"
    ) as caught:
        parse_files(body, INDEX, "foo")

    assert isinstance(caught.value, HttpError)


@pytest.mark.parametrize("version", ["2.0", "010.2"])
def test_newer_repository_major_version_is_refused(version: str) -> None:
    with pytest.raises(
        IndexAccessError, match=f"requires Simple API version {version}"
    ):
        parse_files({"meta": {"api-version": version}, "files": []}, INDEX, "foo")


@pytest.mark.parametrize("version", ["1", "1.0rc1", 2])
def test_invalid_repository_versions_are_reported(version: str | int) -> None:
    with pytest.raises(IndexAccessError, match="invalid Simple API version"):
        parse_files({"meta": {"api-version": version}, "files": []}, INDEX, "foo")


def test_newer_minor_version_warns_and_reads_the_listing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert (
        parse_files({"meta": {"api-version": "01.05"}, "files": []}, INDEX, "foo") == []
    )
    assert "Simple API version 01.05" in caplog.text


def test_missing_version_in_metadata_keeps_the_files() -> None:
    filename = "foo-1.0-py3-none-any.whl"
    data: JsonValue = {"meta": {}, "files": [{"filename": filename, "url": filename}]}

    (wheel,) = parse_files(data, INDEX, "foo")

    assert wheel.filename == filename


def test_empty_listing() -> None:
    assert parse_files({"files": []}, INDEX, "foo") == []


def test_valid_entry(file_entry: dict[str, JsonValue]) -> None:
    expected_type = (
        WheelFile if str(file_entry["filename"]).endswith(".whl") else SdistFile
    )

    (record,) = parse_files({"files": [file_entry]}, INDEX, "foo")

    assert isinstance(record, expected_type)
    assert record.filename == file_entry["filename"]
    assert record.url == file_entry["url"]
    assert record.version == "1.0"


@pytest.mark.parametrize(
    "bad_entry",
    [
        pytest.param("not-a-dict", id="string"),
        pytest.param(42, id="integer"),
        pytest.param(
            {"url": "https://example.com/foo/foo-1.0.whl"}, id="missing-filename"
        ),
        pytest.param({"filename": "foo-2.0-py3-none-any.whl"}, id="missing-url"),
        pytest.param(
            {"filename": 7, "url": "https://example.com/foo/x.whl"},
            id="non-string-filename",
        ),
        pytest.param(
            {"filename": "foo-2.0-py3-none-any.whl", "url": 7}, id="non-string-url"
        ),
    ],
)
@pytest.mark.parametrize("bad_first", [True, False], ids=["bad-first", "bad-last"])
def test_malformed_entry_is_skipped(
    wheel_entry: dict[str, JsonValue], bad_entry: JsonValue, bad_first: bool
) -> None:
    entries: list[JsonValue] = (
        [bad_entry, wheel_entry] if bad_first else [wheel_entry, bad_entry]
    )

    files = parse_files({"files": entries}, INDEX, "foo")

    assert [file.filename for file in files] == [wheel_entry["filename"]]


@pytest.mark.parametrize(
    "bad_url",
    [
        pytest.param("https://[2001:db8::1/foo-2.0.whl", id="open-ipv6"),
        pytest.param("http://2001:db8::1]/foo-2.0.whl", id="closed-ipv6"),
        pytest.param("//[2001:db8::1/foo-2.0.whl", id="relative-ipv6"),
        pytest.param(
            "https://example.com/foo/foo-2.0.whl?sig=\ud800", id="absolute-surrogate"
        ),
        pytest.param("../pool/foo-2.0.whl?sig=\ud800", id="relative-surrogate"),
    ],
)
def test_unusable_url_is_skipped(
    file_entry: dict[str, JsonValue], bad_url: str
) -> None:
    entries: list[JsonValue] = [file_entry | {"url": bad_url}, file_entry]

    files = parse_files({"files": entries}, INDEX, "foo")

    assert [file.url for file in files] == [file_entry["url"]]


@pytest.mark.parametrize(
    ("fields", "advertised", "digest"),
    [
        pytest.param({}, False, None, id="absent"),
        pytest.param({"core-metadata": False}, False, None, id="false"),
        pytest.param({"core-metadata": True}, True, None, id="boolean"),
        pytest.param({"dist-info-metadata": True}, True, None, id="legacy-boolean"),
        pytest.param(
            {"dist-info-metadata": {"sha256": "ab"}},
            True,
            ("sha256", "ab"),
            id="legacy-digest",
        ),
        pytest.param(
            {"core-metadata": False, "dist-info-metadata": {"sha256": "ab"}},
            False,
            None,
            id="false-over-legacy-digest",
        ),
        pytest.param(
            {"core-metadata": True, "dist-info-metadata": False},
            True,
            None,
            id="true-over-legacy-false",
        ),
        pytest.param(
            {"core-metadata": True, "dist-info-metadata": {"sha256": "ab"}},
            True,
            None,
            id="true-over-legacy-digest",
        ),
        pytest.param(
            {
                "core-metadata": {"sha256": "AAAA"},
                "dist-info-metadata": {"sha256": "BBBB"},
            },
            True,
            ("sha256", "aaaa"),
            id="modern-over-legacy-digest",
        ),
        pytest.param(
            {"core-metadata": {"SHA256": "ABCD"}},
            True,
            ("sha256", "abcd"),
            id="uppercase",
        ),
        pytest.param(
            {"core-metadata": {"blake2b": "ab"}}, True, None, id="unsupported"
        ),
        pytest.param(
            {"core-metadata": {"sha512": "ABCD"}},
            True,
            ("sha512", "abcd"),
            id="sha512",
        ),
        pytest.param(
            {"core-metadata": {"sha384": "ABCD"}},
            True,
            ("sha384", "abcd"),
            id="sha384",
        ),
        pytest.param(
            {"core-metadata": {"sha512": "aaaa", "sha256": "bbbb"}},
            True,
            ("sha256", "bbbb"),
            id="prefer-sha256",
        ),
        pytest.param(
            {"core-metadata": {"sha512": "aaaa", "sha384": "bbbb"}},
            True,
            ("sha384", "bbbb"),
            id="prefer-sha384",
        ),
        pytest.param(
            {"core-metadata": {"blake2b": "aaaa", "sha512": "bbbb"}},
            True,
            ("sha512", "bbbb"),
            id="skip-unsupported",
        ),
        pytest.param({"core-metadata": {"sha256": ""}}, True, None, id="empty-digest"),
        pytest.param(
            {"core-metadata": {"sha256": "not-a-digest"}},
            True,
            None,
            id="nonhex-digest",
        ),
        pytest.param(
            {"core-metadata": {"sha256": "", "sha512": "a" * 128}},
            True,
            ("sha512", "a" * 128),
            id="skip-empty-digest",
        ),
    ],
)
def test_listing_advertises_and_binds_wheel_metadata(
    fields: dict[str, JsonValue], advertised: bool, digest: tuple[str, str] | None
) -> None:
    name = "foo-1.0-py3-none-any.whl"
    (wheel,) = parse_files(
        {"files": [{"filename": name, "url": name, **fields}]}, INDEX, "foo"
    )

    assert isinstance(wheel, WheelFile)
    assert wheel.has_metadata is advertised
    assert wheel.metadata_hash == digest


def test_listing_retains_unparsed_integrity_tables() -> None:
    data: JsonValue = {
        "files": [
            {
                "filename": "foo-1.0-py3-none-any.whl",
                "url": "https://example.com/foo-1.0-py3-none-any.whl",
                "hashes": {"SHA256": "A" * 64},
                "core-metadata": {"sha256": "b" * 64},
            },
            {
                "filename": "foo-1.0.tar.gz",
                "url": "https://example.com/foo-1.0.tar.gz",
                "hashes": {"sha256": "c" * 64},
            },
        ],
    }

    wheel, sdist = parse_files(data, INDEX, "foo")

    assert isinstance(wheel, WheelFile)
    assert isinstance(sdist, SdistFile)

    assert wheel.raw_hashes() == {"SHA256": "A" * 64}
    assert wheel.raw_sidecar() == {"sha256": "b" * 64}
    assert sdist.raw_hashes() == {"sha256": "c" * 64}

    assert wheel.hashes == (("sha256", "a" * 64),)
    assert wheel.metadata_hash == ("sha256", "b" * 64)
    assert sdist.hashes == (("sha256", "c" * 64),)


@pytest.mark.parametrize(
    ("flag", "reason"),
    [
        pytest.param({}, False, id="absent"),
        pytest.param({"yanked": False}, False, id="false"),
        pytest.param({"yanked": ""}, False, id="empty-reason"),
        pytest.param({"yanked": True}, True, id="true"),
        pytest.param({"yanked": "release withdrawn"}, "release withdrawn", id="reason"),
    ],
)
def test_listing_keeps_withdrawal_reason_per_file(
    flag: dict[str, JsonValue], reason: bool | str
) -> None:
    first = "foo-1.0-py3-none-any.whl"
    second = "foo-2.0-py3-none-any.whl"
    entries: list[JsonValue] = [
        {"filename": first, "url": first, **flag},
        {"filename": second, "url": second},
    ]

    files = parse_files({"files": entries}, INDEX, "foo")

    assert [(file.filename, file.yanked) for file in files] == [
        (first, reason),
        (second, False),
    ]
