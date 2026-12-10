"""Check GitHub Actions test results and report any unsuccessful job."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence


def _report(jobs: object, allowed_skips: object) -> tuple[bool, list[str]]:
    """Return the overall result and a line for each job."""
    if not isinstance(jobs, dict) or not jobs:
        msg = "Expected a nonempty object of test job results."
        raise ValueError(msg)
    if not isinstance(allowed_skips, list) or any(
        not isinstance(name, str) for name in allowed_skips
    ):
        msg = "Expected a list of job names for allowed skips."
        raise ValueError(msg)

    skips = set(allowed_skips)
    lines: list[str] = []
    passed = True
    for name, job in jobs.items():
        result = job.get("result") if isinstance(job, dict) else None
        if not isinstance(result, str) or not result:
            msg = f"Test job {name!r} is missing its result."
            raise ValueError(msg)

        allowed = result == "skipped" and name in skips
        if result != "success" and not allowed:
            passed = False
        note = " (skip allowed)" if allowed else ""
        lines.append(f"- {name} reported {result!r}{note}")

    return passed, lines


def main(argv: Sequence[str] | None = None) -> int:
    """Report the job results and return the required check's exit status."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("jobs", help="GitHub Actions needs context as JSON")
    parser.add_argument("allowed_skips", help="JSON list of jobs the selector may skip")
    parser.add_argument("--summary", type=Path, help="Append the report to this file")
    args = parser.parse_args(argv)

    # Selection can fail before publishing its list of allowed skips.
    try:
        passed, lines = _report(
            json.loads(args.jobs), json.loads(args.allowed_skips or "[]")
        )
    except ValueError as exc:
        passed, lines = False, [f"Invalid CI job results. {exc}"]

    title = "Required test jobs succeeded" if passed else "Test requirements unmet"
    report = "\n".join((f"## {title}", "", *lines)) + "\n"
    print(report, end="")
    if args.summary is not None:
        with args.summary.open("a", encoding="utf-8") as summary:
            summary.write(report)

    return int(not passed)


if __name__ == "__main__":
    raise SystemExit(main())
