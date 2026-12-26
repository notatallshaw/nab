"""Native candidate identity and reconstruction across the catalogue boundary."""

import copy
import os
import pickle
import subprocess
import sys
from pathlib import Path

from packaging.version import Version

from nab_candidates.records import record_fields, replace_record
from nab_candidates.versions import VersionCandidate
from nab_provider.yanked.catalogue import Candidate, ProviderCandidateCatalogue


def test_native_candidate_identity_preserves_raw_labels_and_withdrawal() -> None:
    original = Candidate("sample[feature]", Version("1.0"), yanked=False)
    same = Candidate("sample[feature]", Version("1.0"), yanked=False)
    different = [
        Candidate("sample", Version("1.0"), yanked=False),
        Candidate("sample[feature]", Version("1"), yanked=False),
        Candidate("sample[feature]", Version("1.0"), yanked=True),
        VersionCandidate("sample[feature]", Version("1.0"), yanked=False),
    ]

    assert {original: "metadata"}[same] == "metadata"
    assert all(original != candidate for candidate in different)
    assert original != object()
    assert len({original, same, *different}) == 1 + len(different)

    assert copy.copy(original) == original
    assert pickle.loads(pickle.dumps(original)) == original  # noqa: S301 - locally created test data.
    assert replace_record(original, yanked=True) == different[2]
    assert record_fields(original) == ("package", "version", "yanked", "label")


def test_native_candidate_pickle_rehashes_under_another_seed() -> None:
    command = [sys.executable, str(Path(__file__).resolve())]
    payload = subprocess.check_output(  # noqa: S603 - run this file at a fixed seed
        [*command, "write"],
        env={**os.environ, "PYTHONHASHSEED": "0"},
        timeout=30,
    )
    subprocess.run(  # noqa: S603 - run this file at a different fixed seed
        [*command, "read"],
        input=payload,
        env={**os.environ, "PYTHONHASHSEED": "1"},
        check=True,
        timeout=30,
    )


def test_extra_base_keeps_its_native_withdrawal_identity() -> None:
    candidate = Candidate("sample[feature]", Version("1.0"), yanked=True)

    base = ProviderCandidateCatalogue.base_candidate(candidate)

    assert type(base) is Candidate
    assert base == Candidate("sample", Version("1.0"), yanked=True)
    assert base.label == "1.0"


def _check_pickle(action: str) -> None:
    """Write the candidate lookup table or verify it in the receiving process."""
    candidate = Candidate("sample", Version("1.0"), yanked=False)
    if action == "write":
        pickle.dump((hash(candidate), {candidate: "metadata"}), sys.stdout.buffer)
        return

    writer_hash, metadata = pickle.load(sys.stdin.buffer)  # noqa: S301 - read this test's own data

    assert isinstance(writer_hash, int)
    assert isinstance(metadata, dict)
    assert writer_hash != hash(candidate)
    assert metadata[candidate] == "metadata"


if __name__ == "__main__":
    _check_pickle(sys.argv[1])
