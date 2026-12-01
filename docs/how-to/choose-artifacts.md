# Choose wheels or allow a metadata build

To require compatible wheels, add this to `pyproject.toml` and run `nab lock`:

```toml
[tool.nab]
dist-policy = "wheel-only"
```

To allow a source distribution for one dependency, add a package override. If that package needs its
backend to determine its dependencies on the host, give it build permission too:

```toml
[tool.nab.packages.demo]
dist-policy = "wheel-or-sdist"
build-policy = "build-remote"
```

See [distribution policy](../reference/distribution-policy.md) for the artifact and metadata
choices. For a lock covering declared platforms, check the
[conditions for host builds](../reference/build-policy.md#declared-targets-and-host-builds).
