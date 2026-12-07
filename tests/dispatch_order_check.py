"""Observe command import, resumption, and invocation in a new interpreter."""

import io
import sys
from contextlib import redirect_stdout

from nab._cli import spec
from nab._cli.dispatch import dispatch
from nab._cli.parse import Parsed, parse


def check_dispatch_order() -> None:
    """Verify the collector can resume after import and before the command runs."""
    target = "tests._dispatch_fixture"
    assert target not in sys.modules
    stdout = io.StringIO()
    events: list[str] = []

    def resume() -> None:
        assert target in sys.modules
        assert stdout.getvalue() == ""
        events.append("resume")

    options = parse(("cache", "dir"), spec.ROOT, spec.COMMANDS, "nab").options
    parsed = Parsed("fixture", {}, options, "nab fixture")
    with redirect_stdout(stdout):
        result = dispatch(
            parsed,
            {"fixture": (target, "report_arguments", "Report arguments.")},
            {},
            resume=resume,
        )

    assert result == (0, "")
    assert events == ["resume"]
    assert stdout.getvalue().strip() == "{}"


if __name__ == "__main__":
    check_dispatch_order()
