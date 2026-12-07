# Project resolution

`engine.py` resolves target environments, coordinates passes for conflicting
dependency groups, and assembles the target locks.

`cache.py` shares source metadata, Git ref selections, and local build
preparation for one resolve. `port.py` defines the fetch operations and settings
the engine needs from its host.
