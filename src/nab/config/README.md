# CLI configuration

`model.py` reads project configuration. `assignments.py` parses command-line assignments, and
`subflags.py` combines flags that set individual table keys.

`values.py` parses configuration values. `hooks.py` supplies values that need context from their
source, such as relative paths and upload cutoffs. `ladder.py` resolves which source wins and
produces the `nab config` reports. `lock_plans.py` reads named lock plans.

`registry.py` is generated from the CLI option definitions by `tasks/gen_cli.py --write`.
