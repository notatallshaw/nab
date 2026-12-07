# CLI configuration

`model.py` reads project configuration. `assignments.py` parses command-line assignments, and
`subflags.py` combines flags that set individual table keys.

The [value readers](values/) validate settings by domain. `hooks.py` supplies context for relative
paths and upload cutoffs. `discovery.py` reads files and environment variables. `ladder.py` applies
precedence and merges table flags. `report.py` renders the winning values and their origins.
`lock_plans.py` reads named lock plans.

`tasks/gen_cli.py --write` rebuilds `registry.py` and the CLI parser tables from the option
definitions and command docstrings. Run it after adding or removing configuration keys.
