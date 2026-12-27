# Contributing

Working on nab itself, rather than installing it as a tool, starts from the workspace check-out.

For code style, diagnostics, configuration options and Markdown, see the
[contributor guidelines](contributor-guidelines.md).

## Pull request titles

Use `type(package): summary` for a change to a shipped package. Use `fix`, `feat`, `perf`, or
`refactor` to describe the change. Use `build(package)` for changes to a distribution's dependencies
or contents. Name each affected distribution once, in alphabetical order, separated by commas.

For tests, documentation, CI, benchmarks, or repository tooling alone, use `test:`, `docs:`, `ci:`,
`bench:`, `build:`, or `chore:`. Choose the prefix from the PR's own diff. A fix with regression
tests still uses `fix(package)`.

```text
fix(nab-index): retry an empty package listing
fix(nab,nab-project): resolve workspace paths beside the project
test: cover nested dependency groups
docs: explain workspace discovery
```

Write a short imperative summary. Use the same convention for new commit subjects when it fits the
individual commit.

## Development install

nab uses [hatch] as its environment manager. Install it, then clone the repository and let it do the
editable installs:

```bash
git clone https://github.com/notatallshaw/nab.git
cd nab
hatch shell
nab --version
```

That shell runs in the check-out's `.venv`, with all workspace distributions installed editable plus
the `tests` and `nox` dependency-groups. The commands below run tools by path, so they work outside
the shell too.

Development and CI dependencies share `pylock.dev.toml` at the repository root. Hatch and nox select
its dependency groups with pip 26.3 or newer. The build backend remains in
`.github/requirements/pylock.build.toml`.

After a lock update, refresh an existing development environment with:

```bash
hatch run python -m pip install -r pylock.dev.toml
```

Ruff and the docs toolchain live in their own hatch environments, reached through `hatch run`.

## Running the tests

Test executable behavior. Do not assert wording in docstrings, comments, Markdown pages or READMEs,
or compare copies of prose. Documentation-only corrections need no regression test. When removing a
wording check, inspect existing behavioral coverage and add a focused test only for a missing
contract. Prove new behavioral tests fail under a relevant code mutation. Keep executable examples,
doctests, documentation builds and tests of documentation generators.

Keep unit tests with the package that owns the behavior. Consumer tests should exercise real wiring
and consumer outcomes, such as a parsed index record reaching a lockfile. Scope fixtures to the
smallest suite that uses them; return fresh mutable data for each case. Test lint settings are
shared through `tests/ruff.toml`.

Use real objects, files and public operations where they let a test observe the result. Use a test
double for a boundary the test needs to control, such as a network response, a clock or a filesystem
error that cannot be produced reliably on all supported platforms.

Reuse `nab_provider.testing.make_wheel`, `make_sdist` and `make_metadata` for ordinary record and
metadata setup. They construct real objects; targets, policies and the dependency scenario belong at
the caller. Project lock tests can use the artifact factories in
`nab-project/tests/lock_artifacts.py`. For project and CLI tests that read local wheels or build
source distributions, use `nab_test_support.coordinator.make_coordinator`. Keep deliberately
malformed records and archive layouts explicit.

For example, a sidecar-backed listing can be set up with:

```python
from nab_provider.testing import make_coordinator, make_metadata, make_wheel

wheel = make_wheel("2.0", package="app")
coordinator = make_coordinator(
    listings={"app": [wheel]},
    metadata_text=make_metadata("app", "2.0", "dep>=1"),
)
```

### Fixture and case design

Use `pending_listings` when a provider test needs a listing to arrive only after its request event
is waited on. This shares the event behavior between provider and engine tests while keeping request
assertions in the test.

Use `pytest.mark.parametrize` when cases share an operation and assertion. Give boundary and
malformed inputs descriptive `pytest.param` IDs so failures identify the case. Keep different
outcomes in separate tests, and avoid Cartesian products when the dimensions do not exercise
independent behavior.

Before removing a repeated test, compare its inputs, fixtures, markers and oracle with the surviving
test. Shared coverage or an identical function body alone does not establish duplication. For parser
rejection cases, include a valid neighboring entry to prove the parser keeps usable data. When
consolidating tests, use targeted mutations to confirm the retained assertions detect the faults
they claim to cover.

Use ordinary `assert` statements in tests and run tests with assertions enabled. In shipped
packages, use a type that guarantees the fields a function needs. If a caller can supply an invalid
value, raise an error that identifies it and explains how to fix it.

### Run the suite

The default suite covers every module under `nab_resolver`, `nab_candidates`, `nab_markersets`,
`nab_provider`, `nab_project`, `nab_index`, and `nab`:

```bash
.venv/bin/python -m pytest                # default selection (no markers)
```

Branch coverage runs through the `coverage` CLI. Each process writes its own data file, so combine
before reporting:

```bash
.venv/bin/python -m coverage erase
.venv/bin/python -m coverage run -m pytest
.venv/bin/python -m coverage combine
.venv/bin/python -m coverage report       # fails below 100 percent
```

Coverage also measures the worker and CLI commands that tests start in subprocesses. Tests that
inspect startup imports run their child interpreter with coverage disabled to keep that observation
focused on nab's imports.

### Test native lockfiles

The root `pyproject.toml` declares a dependency group and a lock plan for each native reader. The
Ubuntu CPython 3.14 job installs PDM, Poetry and uv from their generated locks. To run the same
tests on Linux x86-64 with Python 3.14 and pip 26.3 or newer:

```bash
export LOCKFILE_CONSUMER_ENVS="$(mktemp -d)"
python tasks/install_lock_consumers.py "$LOCKFILE_CONSUMER_ENVS"
python -m pytest tests/test_native_locks.py
```

The development lock omits the three consumer groups. The weekly lock update refreshes their
environments with the repository's seven-day upload cutoff. To update only the consumers, run:

```console
nab lock --all-plans --upgrade
```

### Check one workspace

CI checks each workspace's coverage from its own tests through nox (see `noxfile.py`). Reproduce a
single workspace, or all of them, with:

```bash
.venv/bin/nox -s tests                    # every workspace, each gated
.venv/bin/nox -s tests -- project         # just one workspace
.venv/bin/nox -s standalone               # marker algebra alone
```

`standalone` checks the marker algebra with only its own dependencies installed.

The `All tests pass` check reports each job in the Test workflow. A skipped job satisfies the check
only when test selection allows that skip. A cancelled or abandoned job leaves the check
unsuccessful.

Use `.venv/bin/nox -s dists` to test built wheels and source distributions. This session imports the
resolver in a standalone install and checks the CLI's missing HTTP backend messages in a default nab
install.

Keep subprocess test programs in Python files so the normal tools can check them. Pass test inputs
as arguments or fixture files.

- For import checks, observe what a fresh interpreter loads.
- For CLI exit and stream behavior, run the entry point in a child process and check its status and
  output. Coverage collects results from commands that end through `os._exit`.

### Run generated tests

| Suite      | Command                                                      | What it checks                                               |
| ---------- | ------------------------------------------------------------ | ------------------------------------------------------------ |
| Hypothesis | `.venv/bin/python -m pytest -m property`                     | Generated inputs and sequences of operations against a model |
| CrossHair  | `.venv/bin/python -m pytest -m crosshair nab-resolver/tests` | Symbolic inputs for bounded solver and range properties      |

- Install the `crosshair` group from `pylock.dev.toml` in a Python 3.15 development environment to
  use the same backend as the dedicated CI job.
- CI sets `HYPOTHESIS_PROFILE=ci` for repeatable inputs. For a longer local search, pass
  `--hypothesis-profile=deep` to pytest or set `HYPOTHESIS_PROFILE=deep`.
- Add `--hypothesis-show-statistics` to see each test's example count. Both profiles print a
  `@reproduce_failure` decorator when a failing case can be replayed. Keep a reduced failing input
  as a regular case or a Hypothesis `@example` when it belongs in the regression suite.

Use a plain calculation or a small model to check a property independently of the implementation.
Use a state machine when the result depends on a sequence, such as replacing or removing a cache
entry. Keep a separate example for a known boundary or failure that needs an explicit expected
result.

### Run static checks

Lint and format with ruff, out of the `lint` environment:

```bash
hatch run lint:check
hatch run lint:fmt
```

Use relative imports inside a package, such as `from .ranges import Range` inside `nab_resolver`.
Other distributions and their tests import the installed package by name.

Type-check through nox, which installs the selected checker group from the shared lock and runs it
over its own scope:

```bash
.venv/bin/nox -s "types(checker='pyright')"   # or mypy, ty, pyrefly, zuban
```

All five checkers cover the packages, benchmarks, build fixtures and scripts in `tasks/`. See
`TYPED_TREES` and `TYPED_SCRIPTS` in `noxfile.py` for the shared paths. Pyright also checks the test
suites and their fixtures. Its workspace roots are listed under `[tool.pyright]` in
`pyproject.toml`.

## The build backend

nab builds its distributions with `--no-isolation`, so the backend must be installed before the
build. `tasks/refresh_locks.py` locks `[build-system].requires` into
`.github/requirements/pylock.build.toml` with `nab lock --build-requirements`. The `dists` nox
session, release workflow, and `hatch run release:build` install that lock.

One lock serves all workspace packages while they declare the same `[build-system]`. The refresh
script checks that before writing, then checks the build and development locks agree on shared
packages.

When a test in `nab-index`, `nab-provider` or `nab-resolver` imports a new module from
`nab_test_support`, add that file to the package's `[tool.hatch.build.targets.sdist.force-include]`
table. Keep the helpers out of wheels. Each of these archives includes `tasks/sdist-hatch.toml` as
`hatch.toml`. Its `[build]` table replaces the workspace rules so a rebuild uses the extracted
files. Check both build paths if you add package-specific wheel settings.

## Building the docs

```bash
hatch run docs:build     # sphinx-build -n -W, warnings are errors
hatch run docs:serve     # live-reloading preview
```

The `docs` group in `pylock.dev.toml` supplies CI and Read the Docs. Its Sphinx toolchain requires
Python 3.12 or newer; the build environments use Python 3.13. `docs-live` also pins the preview
server.

Refresh the development, build and native lockfile consumer locks with the current checkout:

```bash
.venv/bin/nox -s locks -- --upgrade
```

CI checks them with `nox -s locks -- --locked`. The seven-day upload cutoff stays anchored to the
committed lock unless `--upgrade` is given.

## Coverage policy

Every workspace package requires 100 percent branch coverage. The limit is defined by
`fail_under = 100` in the `[tool.coverage.report]` section of `pyproject.toml`.

### Workspace coverage

The full local suite under `coverage run -m pytest` checks all distributions together. Nox splits
them per workspace in CI and runs each suite once, appending to one coverage data file. Its result
includes the workspace's own suites plus every suite run before it.

The `candidates` workspace tests `nab-candidates` with `nab-resolver` and `packaging` before
installing `nab-provider`.

`nab_index` and `nab_provider` are checked in the `project` workspace; reaching every line of both
takes `nab-project/tests` as well as `nab-provider/tests`. The `provider` workspace runs
`nab-markersets/tests` and `nab-provider/tests` with the base index records and checks
`nab_markersets`. The distribution checks install `nab-index` and `nab-provider` separately without
HTTP backends.

When code is unreachable from the default suite, prefer:

- `# pragma: no cover` for a platform-specific or defensively unreachable line.
- `raise RuntimeError("Bug: unreachable")` style guards: `coverage` excludes those automatically via
  the `raise RuntimeError.*unreachable` pattern in `[tool.coverage.report].exclude_also`.

[hatch]: https://hatch.pypa.io/
