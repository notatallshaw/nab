"""A terminal for command tests. A plain StringIO represents a pipe."""

import io

from nab._compat import override


class Terminal(io.StringIO):
    @override
    def isatty(self) -> bool:
        return True
