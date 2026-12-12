# nab-project

Use `nab-project` to resolve project dependencies, build wheels from source and write lockfiles. It
fetches distributions through [`nab-index`](https://pypi.org/project/nab-index/) and applies
packaging rules through [`nab-provider`](https://pypi.org/project/nab-provider/). The API is
experimental. Pin an exact version when embedding it.

## Resolve for the current interpreter

```python
from pathlib import Path

from nab_index.http.urllib3 import Urllib3AsyncTransport
from nab_project.inputs import ResolveInputs
from nab_project.resolve import resolve_for_targets
from nab_provider.targets.model import ResolveTarget


def project_versions(path: Path, inputs: ResolveInputs) -> dict[str, str]:
    result = resolve_for_targets(
        path,
        Urllib3AsyncTransport(),
        targets=[ResolveTarget.for_host()],
        inputs=inputs,
    )
    result.raise_for_failure()
    return {
        name: str(version) for name, version in result.target_results[0].pins.items()
    }
```

Call `project_versions(Path("pyproject.toml"), ResolveInputs())` to use PyPI. To supply your own
indexes, pass `ResolveInputs(indexes=...)`.

A failed target also produces a result, so call `raise_for_failure()` before using its pins.

To read Nab's configuration files, also install the matching `nab` distribution. Import
`read_pyproject_config` and `plan_targets` from `nab.config.model`, then call
`config = read_pyproject_config(path)`. Pass `inputs=config.resolve_inputs()` and
`targets=plan_targets(config)` to `resolve_for_targets`.

If your application has already read the project, parse the UTF-8 bytes once with
`document = nab_project.toml_io.loads(contents)`. Pass `project_document=document` and the original
path to both `read_pyproject_config` and `resolve_for_targets`. You can also supply a dictionary
such as `{"project": {"dependencies": ["requests>=2"]}}` without writing a file.

Keep the document unchanged across both calls. The path locates the workspace and anchors relative
sources. Other inputs, including `nab.toml` and local dependency metadata, still come from disk.

For the requirements behind the selected versions, pass `include_dependency_requirements=True`. Each
successful target result then exposes them through `dependency_requirements()`.

See the [fetch modules](src/nab_project/fetch/README.md) for index routing, prefetching and worker
lifetime.

## Read source metadata

Use `nab_project.build_backend.extract_static_metadata(path)` to read the dependencies, extras,
version and Python requirement of a local project. It returns `None` when those fields need a
backend. To allow a backend run, call `extract_metadata(path, config=inputs)` with the project's
`ResolveInputs`. The backend runs with its own build requirements in a temporary environment.

See the [source build modules](src/nab_project/_build/README.md) for the hook sequence and the
modules that implement it.
