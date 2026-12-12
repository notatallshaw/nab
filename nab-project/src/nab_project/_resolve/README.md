# Project resolution

`engine.py` runs the target and base passes from a plan in `project_input.plan` and assembles the
target locks. Project input parsing and conflict selection happen before the engine runs.

`cache.py` shares source metadata, Git ref selections, and local build preparation for one resolve.
`port.py` defines the fetch operations and settings the engine needs from its host.
