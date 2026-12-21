# Test workflow

`select_tests.py` compares the pull request with its base and reads the dependency lists in
`noxfile.py`. It tells the Test workflow which workspaces and auxiliary jobs to run and which jobs
may be skipped.

`check_test_results.py` reads GitHub's job results and the selector's allowed skips. It writes the
same report to the job log and summary. A failing, cancelled, abandoned or unexpectedly skipped job
leaves `All tests pass` unsuccessful.

`check_target.py` compares a declared target's markers and ordered wheel tags with the running
interpreter. The comparison runs for changes to target code or CI, on main and on manual runs.

The regular CPython jobs use the packaging version installed with nox. Extra jobs install the same
wheel from `pylock.dev.toml` and use the checkout directly. These cover PyPy, GraalPy, additional
CPython builds and Linux containers. The containers use Debian for glibc and Alpine for musl. QEMU
runs Armv7, PowerPC little-endian, s390x and RISC-V interpreters. The container mounts the checkout
and the reference package read-only and runs without network access.

The Android job uses the CPython release testbed to run the same check in an x86-64 emulator.
