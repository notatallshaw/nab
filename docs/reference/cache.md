# On-disk cache

Nab caches index listings, package metadata, and source and build artifacts for later resolves. Use
[`nab cache`](cli.md) to inspect or clear that data. The default directory is `$XDG_CACHE_HOME/nab`
when set, otherwise `~/.cache/nab`.

| Option             | Effect                                                 |
| ------------------ | ------------------------------------------------------ |
| `--cache-dir PATH` | Use the specified cache directory.                     |
| `--no-cache`       | Disable the persistent cache for this run.             |
| `--offline`        | Use cached index data without making network requests. |

## Verifying and clearing

```bash
nab cache dir
nab cache verify
nab cache clear simple
```

`nab cache dir` prints the cache path for the current directory. `nab cache verify` checks the
stored checksums and record formats. It reports corrupt records and unreadable directories on
standard output, continues checking other entries, and exits with status 1 if it finds a problem. A
clean cache produces no output.

Verification accepts structurally valid records even after their freshness window ends. It skips
clones, extracted source archives, and unpacked build-wheel files. During installation, nab checks
the selected wheel's artifact hash and verifies any cached unpacked files it uses.

Use `nab cache clear KIND` to remove one kind of cached data, including its older bucket versions.

| Kind                | Data removed                                             |
| ------------------- | -------------------------------------------------------- |
| `all` (default)     | All cached data, including clones and extracted archives |
| `archive`           | Extracted direct archives                                |
| `build-metadata`    | Metadata from source builds                              |
| `build-wheels`      | Downloaded wheels and unpacked files for isolated builds |
| `dependency-inputs` | Cached dependency declarations from source archives      |
| `metadata`          | Wheel metadata                                           |
| `sdist`             | Source distribution metadata and cached build archives   |
| `simple`            | Raw and parsed index listings and cached misses          |
| `vcs`               | Repository clones                                        |

`verify` and `clear` both refuse a root that does not look like a nab cache and never follow a
symlink out of it.

## Cache write failures

If an index cache write fails, nab warns once and continues fetching. Existing readable records stay
available. Materializing a new clone or archive in the persistent cache needs a writable directory.
With `--no-cache`, nab keeps source trees and downloaded build wheels in temporary directories.
Isolated builds in the same resolution can reuse a wheel if it matches the selected digest.

Set `cache = false` in `nab.toml` or `NAB_CACHE=false` to disable cache use by default. The CLI
cache flags override those sources.

## Freshness

Within a resolution, nab can reuse a project listing across targets and compatible builds. The
freshness rules below apply when reading from the persistent cache.

| Cached record              | Online reuse                                                    |
| -------------------------- | --------------------------------------------------------------- |
| Index listing              | Reuse during its freshness window. Revalidate after it expires. |
| Index 404                  | Reuse during a freshness window of at most 600 seconds.         |
| Package metadata           | Reuse by artifact without revalidation.                         |
| Source archives for builds | Check the archive against the hash in the index listing.        |

Nab sends `If-None-Match` for a stale listing with a usable ETag and a recorded page URL. A
`304 Not Modified` from that page refreshes the cached listing. If a redirect leads to a different
page, nab fetches its body even if the ETag matches.

`no-cache` and `no-store` give listings and cached 404 responses a zero freshness window.
[An explicit freshness override](package-policy.md) can extend a listing's window. Offline lookups
can still use a stored listing or 404 after it expires.

For the directory layout and parsed index records, see [cache storage](cache-storage.md).
