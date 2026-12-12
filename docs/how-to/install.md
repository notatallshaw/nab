# Install nab

Install nab as an isolated tool. It runs on CPython 3.10 and newer.

## Install a command or run it once

| Tool | Install the `nab` command | Run once            |
| ---- | ------------------------- | ------------------- |
| pipx | `pipx install nab`        | `pipx run nab lock` |
| uv   | `uv tool install nab`     | `uvx nab lock`      |

After installing, run `nab --version` to check which release is on your path. For one-off use,
replace `nab` in the guides with `pipx run nab` or `uvx nab`.

## Picking an HTTP backend

The CLI installs urllib3 by default. If you use the index library directly, install
`nab-index[urllib3]` for urllib3. The base `nab-index` package works with local files or a transport
you supply.

To use httpx2 with the CLI, install the extra with the same tool you used to install nab.

| Installation               | Command                              |
| -------------------------- | ------------------------------------ |
| uv tool                    | `uv tool install 'nab[httpx2]'`      |
| Existing pipx installation | `pipx install --force 'nab[httpx2]'` |

Then run `nab lock --http-backend httpx2`. For a one-off run, use
`uvx --from 'nab[httpx2]' nab lock --http-backend httpx2` or
`pipx run --spec 'nab[httpx2]' nab lock --http-backend httpx2`.

The selected backend also fetches build dependencies, including dependencies of nested builds.

For httpx, install `nab[httpx]` and select `--http-backend httpx`. Each extra includes the `h2`
package for HTTP/2 support. Missing dependencies produce an installation hint when selecting the
backend.

All backends use system certificates through truststore.

## Installing from a checkout

Use the [development install](../contributing.md) to run an unreleased revision from a checkout.

Once `nab --version` succeeds, [make your first lock](../tutorial/getting-started.md).
