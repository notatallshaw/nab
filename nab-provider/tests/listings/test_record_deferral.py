"""Deferred integrity parsing on the Simple-API records."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from nab_index.simple import files as records
from nab_index.simple.json_values import JsonObject, JsonValue
from nab_provider.index.files import (
    SdistFile,
    WheelFile,
    defer_hashes,
    defer_sidecar_hash,
    rehydrated_wheel,
    release_wheel_payload,
)
from nab_provider.testing import make_wheel

DIGEST = "a" * 64
SHA512_DIGEST = "b" * 128
SHA256 = "sha256"
SHA512 = "sha512"
_TIMEOUT = 10.0


class AlgorithmText(str):
    """A digest name supplied by a caller as a string subclass."""

    __slots__ = ()


def _deferred_wheel(hashes: JsonValue, *, sidecar: JsonValue) -> WheelFile:
    """A wheel holding ``hashes`` and ``sidecar`` as the index served them."""
    wheel = WheelFile(
        filename="pkg-1.0-py3-none-any.whl",
        url="https://files.example/pkg-1.0-py3-none-any.whl",
        version="1.0",
        requires_python=None,
        has_metadata=True,
        upload_time=None,
    )
    defer_hashes(wheel, hashes)
    defer_sidecar_hash(wheel, sidecar)
    return wheel


def _rehydrated_wheel(table: JsonObject) -> WheelFile:
    """A wheel rebuilt from a cached listing row that holds ``table`` for both fields."""
    return rehydrated_wheel(
        filename="pkg-1.0-py3-none-any.whl",
        url="https://files.example/pkg-1.0-py3-none-any.whl",
        version="1.0",
        requires_python=None,
        has_metadata=True,
        upload_time=None,
        hashes=table,
        size=None,
        metadata_hash=table,
    )


def _deferred_sdist(hashes: JsonValue) -> SdistFile:
    """A source distribution holding ``hashes`` as the index served them."""
    sdist = SdistFile(
        filename="pkg-1.0.tar.gz",
        url="https://files.example/pkg-1.0.tar.gz",
        version="1.0",
        requires_python=None,
        upload_time=None,
    )
    defer_hashes(sdist, hashes)
    return sdist


def test_a_first_read_parses_the_table_the_index_served() -> None:
    wheel = _deferred_wheel({"SHA256": DIGEST.upper()}, sidecar={"sha256": DIGEST})

    assert wheel.hashes == ((SHA256, DIGEST),)
    assert wheel.metadata_hash == (SHA256, DIGEST)


def test_a_second_read_returns_the_value_the_first_stored() -> None:
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})
    hashes = wheel.hashes
    metadata_hash = wheel.metadata_hash

    assert wheel.hashes is hashes
    assert wheel.metadata_hash is metadata_hash


def test_a_lone_sha256_table_is_held_as_the_digest_alone() -> None:
    """The compact form is why a deferred record costs less than the served dict."""
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})

    assert wheel._raw_hashes == DIGEST
    assert wheel._raw_metadata == DIGEST


def test_a_lone_other_algorithm_table_is_held_as_a_pair() -> None:
    """Only sha256 can be held as the digest alone; another name is kept beside it."""
    wheel = _deferred_wheel(
        {"sha512": SHA512_DIGEST}, sidecar={"sha512": SHA512_DIGEST}
    )

    assert wheel._raw_hashes == (SHA512, SHA512_DIGEST)
    assert wheel._raw_metadata == (SHA512, SHA512_DIGEST)


def test_a_lone_sha256_whose_digest_is_not_a_string_keeps_its_name() -> None:
    """Only a string digest can stand for the table, so a non-string keeps its name."""
    wheel = _deferred_wheel({"sha256": 7}, sidecar={"sha256": 7})

    assert wheel._raw_hashes == (SHA256, 7)
    assert wheel._raw_metadata == (SHA256, 7)

    assert wheel.raw_hashes() == {"sha256": 7}
    assert wheel.raw_sidecar() == {"sha256": 7}


def test_a_many_algorithm_table_is_held_as_it_stands() -> None:
    table: JsonObject = {"sha256": DIGEST, "sha512": "f" * 128}

    wheel = _deferred_wheel(table, sidecar=table)

    assert wheel._raw_hashes == table
    assert wheel._raw_metadata == table


def test_a_rehydrated_lone_sha256_table_is_held_as_the_digest_alone() -> None:
    """A row rebuilt from a cached listing takes the same compact form."""
    wheel = _rehydrated_wheel({"sha256": DIGEST})

    assert wheel._raw_hashes == DIGEST
    assert wheel._raw_metadata == DIGEST

    assert wheel.hashes == ((SHA256, DIGEST),)
    assert wheel.metadata_hash == (SHA256, DIGEST)
    assert wheel.raw_hashes() == {"sha256": DIGEST}


def test_a_rehydrated_one_algorithm_table_keeps_the_name_the_row_carried() -> None:
    algo = b"sha512".decode()
    assert algo is not SHA512

    wheel = _rehydrated_wheel({algo: SHA512_DIGEST})

    hashes, sidecar = wheel.raw_hashes(), wheel.raw_sidecar()
    assert isinstance(hashes, dict)
    assert isinstance(sidecar, dict)
    assert hashes == sidecar == {algo: SHA512_DIGEST}
    assert next(iter(hashes)) is algo
    assert next(iter(sidecar)) is algo

    # Reading the field parses and interns, so the pair a caller sees is unchanged.
    assert wheel.hashes == ((SHA512, SHA512_DIGEST),)
    assert wheel.hashes[0][0] is SHA512


def test_a_rehydrated_table_with_multiple_algorithms_is_kept_whole() -> None:
    table: JsonObject = {"sha256": DIGEST, "sha512": "f" * 128}
    wheel = _rehydrated_wheel(table)

    assert wheel.raw_hashes() is table
    assert wheel.raw_sidecar() is table


def test_a_read_keeps_the_table_it_parsed() -> None:
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})

    assert wheel.hashes == ((SHA256, DIGEST),)
    assert wheel.raw_hashes() == {"sha256": DIGEST}

    assert wheel.metadata_hash == (SHA256, DIGEST)
    assert wheel.raw_sidecar() == {"sha256": DIGEST}


@pytest.mark.parametrize(
    ("field", "parser", "expected"),
    [
        ("hashes", "parse_hash_table", ((SHA256, DIGEST),)),
        ("metadata_hash", "sidecar_hash", (SHA256, DIGEST)),
    ],
)
def test_two_threads_reading_one_deferred_field_both_get_it(
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    parser: str,
    expected: object,
) -> None:
    """A listing's records are read by the fetching and the resolving thread."""
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})
    parse = getattr(records, parser)
    both_reading = threading.Barrier(2, timeout=_TIMEOUT)

    def wait_then_parse(value: object) -> object:
        both_reading.wait()
        return parse(value)

    monkeypatch.setattr(records, parser, wait_then_parse)

    seen: list[object] = []
    failures: list[AttributeError] = []

    def read() -> None:
        try:
            seen.append(getattr(wheel, field))
        except AttributeError as exc:
            failures.append(exc)

    readers = [threading.Thread(target=read) for _ in range(2)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(_TIMEOUT)

    assert failures == []
    assert seen == [expected, expected]


def test_a_value_that_is_not_a_table_defers_nothing() -> None:
    wheel = _deferred_wheel(["sha256", DIGEST], sidecar=True)

    assert wheel.raw_hashes() is None
    assert wheel.raw_sidecar() is None
    assert wheel.hashes == ()
    assert wheel.metadata_hash is None


def test_a_table_with_a_string_subclass_key_keeps_the_original() -> None:
    table: JsonObject = {AlgorithmText("SHA512"): SHA512_DIGEST}
    wheel = _deferred_wheel(table, sidecar=True)

    assert wheel.raw_hashes() is table
    assert wheel.hashes == ((SHA512, SHA512_DIGEST),)


def test_a_source_distribution_has_no_sidecar_hash_to_defer() -> None:
    sdist = _deferred_sdist({"sha256": DIGEST})

    with pytest.raises(AttributeError, match="metadata_hash"):
        sdist.metadata_hash  # noqa: B018


def test_deferral_does_not_answer_for_an_unknown_attribute() -> None:
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})

    with pytest.raises(AttributeError, match="no_such_field"):
        wheel.no_such_field  # noqa: B018


def test_releasing_a_wheel_drops_the_tables_it_deferred() -> None:
    """The listing filter releases a refused wheel; the raw tables go with it."""
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})

    release_wheel_payload(wheel)

    assert wheel.raw_hashes() is None
    assert wheel.raw_sidecar() is None
    assert wheel.hashes == ()
    assert wheel.metadata_hash is None


def test_releasing_a_wheel_clears_what_a_fetch_would_have_read() -> None:
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})

    release_wheel_payload(wheel)

    assert wheel.url == ""
    assert wheel.has_metadata is False
    assert wheel.metadata_url is None


def test_releasing_a_wheel_that_deferred_nothing_keeps_its_parsed_values() -> None:
    """Only the raw tables go, and a record built from parsed values holds none."""
    wheel = WheelFile(
        filename="pkg-1.0-py3-none-any.whl",
        url="https://files.example/pkg-1.0-py3-none-any.whl",
        version="1.0",
        requires_python=None,
        has_metadata=True,
        upload_time=None,
        hashes=((SHA256, DIGEST),),
        metadata_hash=(SHA256, DIGEST),
    )

    release_wheel_payload(wheel)

    assert wheel.url == ""
    assert wheel.hashes == ((SHA256, DIGEST),)
    assert wheel.metadata_hash == (SHA256, DIGEST)


def test_releasing_a_wheel_leaves_the_rest_of_the_record_readable() -> None:
    """The version tallies and the diagnosis walk still read the record."""
    wheel = _deferred_wheel({"sha256": DIGEST}, sidecar={"sha256": DIGEST})

    release_wheel_payload(wheel)

    assert wheel.filename == "pkg-1.0-py3-none-any.whl"
    assert wheel.version == "1.0"
    assert wheel.upload_time is None
    assert wheel.requires_python is None


def test_metadata_url_keeps_a_snapshot_during_payload_release() -> None:
    """Pause the URL's truth check while the other thread releases its slot."""
    read_started = threading.Event()
    release_complete = threading.Event()

    class PausingURL(str):
        """Expose the scheduling gap between a truth check and URL parsing."""

        __slots__ = ()

        def __bool__(self) -> bool:
            read_started.set()
            if not release_complete.wait(_TIMEOUT):
                raise TimeoutError("payload release did not finish")
            return len(self) > 0

    url = "https://files.example/pkg-1.0-py3-none-any.whl#sha256=abc"
    wheel = make_wheel(url=PausingURL(url))
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(lambda: wheel.metadata_url)
        try:
            assert read_started.wait(_TIMEOUT)
            release_wheel_payload(wheel)
        finally:
            release_complete.set()
        assert pending.result(timeout=_TIMEOUT) == (
            "https://files.example/pkg-1.0-py3-none-any.whl.metadata"
        )

    assert wheel.metadata_url is None
