# Test workflow

`select_tests.py` compares the pull request with its base and reads the dependency lists in
`noxfile.py`. It tells the Test workflow which workspaces and auxiliary jobs to run and which jobs
may be skipped.

`check_test_results.py` reads GitHub's job results and the selector's allowed skips. It writes the
same report to the job log and summary. A failing, cancelled, abandoned or unexpectedly skipped job
leaves `All tests pass` unsuccessful.
