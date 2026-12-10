"""Write and read a range using different interpreter hash seeds."""

from __future__ import annotations

import pickle
import sys
from pathlib import Path

from nab_resolver.ranges import Range


def write_range(path: Path) -> None:
    """Warm the range's hash before saving it with a seed-dependent sentinel."""
    value = Range.at_least(3)
    hash(value)
    with path.open("wb") as handle:
        pickle.dump((hash("_PositiveInfinity"), value), handle)


def read_range(path: Path) -> None:
    """Verify that the restored range hashes and indexes under the reader's seed."""
    with path.open("rb") as handle:
        writer_hash, restored = pickle.load(handle)  # noqa: S301 - read the test's own pickle

    assert writer_hash != hash("_PositiveInfinity")
    fresh = Range.at_least(3)
    assert hash(restored) == hash(fresh)
    assert {restored: "restored"}[fresh] == "restored"
    assert len({restored, fresh}) == 1


if __name__ == "__main__":
    checks = {"write": write_range, "read": read_range}
    checks[sys.argv[1]](Path(sys.argv[2]))
