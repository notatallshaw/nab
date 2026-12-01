# Code and documentation guidelines

For development setup and verification commands, see [Contributing](contributing.md).

## Version recommendations

Never recommend `===` in diagnostics, generated configuration, or usage examples. PEP 440
[arbitrary equality] is a legacy compatibility escape hatch. Use ordinary specifiers such as `==`
for version pins, and preserve support for user-supplied specifiers.

A public-version pin such as `==3.0` also matches local builds such as `3.0+local`. When suggesting
a policy exception, exclude ranges already setting the same field; for example, `==3.0,!=3.0+local`
avoids an existing `==3.0+local` rule. If no standard selector can express a disjoint exception,
explain how to revise the scoped rules or remove the project-wide restriction. Do not substitute
`===` to avoid overlap.

## Checking policy

Ruff enables `ALL`, with the exceptions in `pyproject.toml` and the test-directory configs.
Formatting and linting include shipped `_build` modules; disposable build output stays excluded.
Hook revisions and the shared development lock pin the reviewed tool versions. Refresh
`pylock.dev.toml` after changing a dependency group.

Mypy and Zuban use strict checking. Pyrefly and ty enable every diagnostic, with the exceptions
below. Pyright enables strict inference and strict diagnostics individually because its named strict
mode does not allow diagnostic exceptions. Nox owns the full source scope for both local Hatch
commands and CI; ty receives explicit filenames so its directory exclusions cannot omit `_build`.

| Exception                                             | Reason                                                                                                                                                                                                                                            |
| ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Dynamic `Any` and unknown-container diagnostics       | Generic resolver interfaces and JSON/TOML adapters validate dynamic values at their existing boundaries. Blanket casts or repeated assertions would restate those contracts. Mypy still rejects untyped definitions and accidental `Any` returns. |
| Truthiness diagnostics                                | Empty strings, containers, and `None` intentionally share branches. Explicit `bool()` wrappers would obscure ordinary Python conditions.                                                                                                          |
| Unused call results                                   | Calls that write files, parse for validation, or update state need no artificial `_ =` assignment. Unawaited coroutines remain errors.                                                                                                            |
| Static reachability and redundant `isinstance` guards | Public entry points also reject values outside their annotations. These checks remain in the runtime code.                                                                                                                                        |
| Private usage and unused helpers                      | Internal compatibility helpers have callers outside the selected source trees. Import boundaries are checked by `tasks/check_boundaries.py`.                                                                                                      |
| TypedDict open unpacking                              | The Python 3.10 API does not require PEP 728 closed dictionaries. Known internal records are unpacked without casts or an additional runtime dependency floor.                                                                                    |
| Exception superclass calls                            | Internal signal exceptions retain context without a redundant superclass call.                                                                                                                                                                    |
| Cross-checker casts                                   | Pyrefly can narrow checked `Literal` conversions that Mypy and ty still require. Zuban's recursive marker-alias narrowing has one documented line exception.                                                                                      |
| Test annotation completeness                          | Pyright keeps checking resolver tests while allowing unannotated fixtures and generic strategy annotations. Production definitions retain completeness checks.                                                                                    |

## Diagnostic suggestions

Keep corrective actions separate from the cause of an error:

```python
from nab_resolver.diagnostics import DiagnosticMessage, Suggestion

raise ValueError(
    DiagnosticMessage(
        "the required artifact is unavailable",
        suggestions=(Suggestion("select a release that publishes the artifact"),),
    )
)
```

Raise or log the structured value. The command renderer supplies `try:` lines, verbosity and
deduplication. Use `error_message(error).prefixed(...)` when adding context to an existing error;
formatting it into another string would discard its structure. Include any condition or package,
version or index scope in the action, so a different correction is kept distinct.

Retain candidate-rejection suggestions until final failure. Tests should cover a successful
fallback, an unrelated failure, repeated failures across targets and a fresh command. Do not add
per-file bookkeeping solely to improve a failure message.

## Code readability

Before opening or updating a pull request, read each changed function in full after formatting.
Separate validation, setup, cache access, state changes and output with blank lines where they are
independent steps. Keep a cohesive call, literal or sequence of field assignments together. Tests
need the same separation between setup, the operation and assertion groups.

Add a short comment when novel code relies on a non-obvious cache, ownership or concurrency rule.
Explain why the step is needed; avoid repeating what the statement says. A function docstring and a
formatter cannot replace this review of the body.

Review each stacked pull request against its own parent. Put readability fixes on the pull request
that introduces or changes the function, then rebase its descendants. Keep behavior, failure order,
public interfaces and measurement boundaries unchanged.

## Adding configuration options

Declare settings in `src/nab/_cli/definition/options.py` with a `Layer`, source scope, parser and
renderer:

- Project policy stays in project configuration.
- User runtime and workflow settings also have `NAB_*` variables.
- Every key accepts a namespaced `--setting` assignment, including structured values without a named
  flag.

The declaration rejects CLI-only settings and keys without a CLI route. Shortcuts must identify an
existing configuration key or registered environment form.

Mark input/output selectors and one-run actions explicitly. A scalar preference cannot be marked as
an action to bypass layering.

Regenerate both projections after changing the declaration:

```bash
python tasks/gen_cli.py --write
python tasks/gen_bijection.py --write
```

Keep behavior tests for source precedence, actual command consumption and replay. The surface checks
belong in `tests/test_option_surfaces.py`; configuration assignments are exercised in
`tests/test_setting_overrides.py`.

## Markdown source

Use relative Markdown links between pages so a reader can follow them on GitHub or Read the Docs.
GitHub displays `docs/README.md` when someone opens the documentation directory. The Sphinx
`index.rst` includes the same page and supplies the site's sidebar. For a new page, add a link from
a related guide or reference and list it in the relevant `.rst` table of contents.

Use `hatch run lint:fmt` to format Markdown and Python, or `hatch run lint:fmt-check` to check both.
The Markdown formatter runs on Python 3.13, matching CI, with MyST, definition-list, and GitHub
alert plugins. It checks that formatting preserves the parsed document.

Wrap prose at 100 columns and separate paragraphs with a blank line. Code blocks, table cells, and
links that cannot be split may exceed that width. Use ATX headings, fenced code blocks, consecutive
ordered lists, and consistent table spacing. The formatter owns whitespace and list layout; it
leaves code examples intact. Generated CLI tables follow the same layout and remain reproducible
with `python tasks/gen_cli.py --check`.

MyST roles, targets, and directives require the MyST plugin. Definition lists require their own
plugin. GitHub alert markers must stay on their own line, so the alert plugin is required too.
CommonMark-only linters cannot validate those extensions; Sphinx runs with nitpicky reference
checking and treats warnings as errors. The existing Typos hook checks words in prose.

[arbitrary equality]: https://packaging.python.org/en/latest/specifications/version-specifiers/#arbitrary-equality
