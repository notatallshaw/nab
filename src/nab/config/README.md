# CLI configuration

`model.py` reads project configuration. `assignments.py` parses command-line assignments, and
`subflags.py` combines flags that set individual table keys.

`values.py` parses configuration values. `hooks.py` supplies values that need context from their
source, such as relative paths and upload cutoffs. `ladder.py` resolves which source wins and
produces the `nab config` reports. `lock_plans.py` reads named lock plans.

`tasks/gen_cli.py --write` rebuilds `registry.py` and the CLI parser tables from the option
definitions and command docstrings. Run it after adding or removing configuration keys.
