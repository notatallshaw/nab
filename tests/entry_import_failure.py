"""Stand in for a CLI module that fails while startup imports it."""

import gc

assert not gc.isenabled()
message = "The fixture CLI cannot be imported"
raise ImportError(message, name=__name__)
