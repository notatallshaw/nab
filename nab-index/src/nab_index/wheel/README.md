# Wheel metadata

`metadata.py` reads local wheels and validates that the archive has a single top-level `.dist-info`
directory for the expected distribution. The local index, HTTP range reader, and build runner share
member selection. The flat wheelhouse listing parses only the `Requires-Python` header from the
metadata.

`range.py` provides `WheelRangeReader`, which fetches the ZIP directory and METADATA member over
HTTP. It remembers which range requests a server accepts for the lifetime of a fetch coordinator.
When the server returns a complete wheel, the reader checks any published artifact hash available to
it.
