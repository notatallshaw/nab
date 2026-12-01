# Cache storage

To inspect or clear cached data, see [on-disk cache commands](cache.md#verifying-and-clearing).

## Layout

Each record nab writes is one file under a versioned bucket directory. Bumping a bucket's version
suffix retires the old records: the stale directory is harmless and `nab cache clear` reclaims it.
Older `sdist-v2/` and `sdist-v1/` records are carried forward when the current bucket misses.

| Bucket                      | Holds                                                      |
| --------------------------- | ---------------------------------------------------------- |
| `simple-v5/`                | the Simple-API listing body and a `.policy` sidecar        |
| `simple-parsed-v2/`         | the parsed listing and reusable target file filters        |
| `simple-neg-v1/`            | a short-lived record that a name returned a 404            |
| `metadata-v2/`              | PEP 658 metadata and recovered wheel `METADATA`, immutable |
| `build-metadata-v1/`        | generated metadata for opted-in source builds              |
| `build-wheels-v1/`          | verified wheel downloads for isolated builds               |
| `build-wheels-unpacked-v1/` | unpacked library files for isolated builds                 |
| `sdist-v3/`                 | an sdist's `PKG-INFO` and `pyproject.toml`, immutable      |
| `sdist-v2/`                 | the retired binary records                                 |
| `sdist-v1/`                 | the same records in the retired JSON format                |

Named lock plans that import dependency declarations from a source archive also use
`dependency-inputs-v1/`. Each record holds one declaration file, keyed by the archive hash and the
file's relative path. `nab cache verify` checks that identity and the content checksum.
`nab cache clear` removes these records along with the index cache.

### Index records

A matching `sdist-v2/` binary record or `sdist-v1/` JSON record is copied into `sdist-v3/` when the
current bucket misses. The original remains available to older Nab versions.

Current response records carry a format marker and SHA-256 checksum around their payload. Writes use
buffered atomic replacement, and reads reject incomplete or changed records. After an abrupt
shutdown a cache entry may need rebuilding or refetching. Lockfile write synchronization is
unchanged.

Index response records are keyed per index, so two indexes never share an entry. Enabling
[`cache-built-metadata`](package-policy.md#cache-built-metadata) also caches the backend's validated
PEP 517 metadata for eligible hashed source archives. Declared
[VCS and archive sources](dependency-sources.md#repeatable-source-builds) can opt into the same
cache.

For the same archive URL, equivalent versions such as `1` and `1.0` share an sdist record. Older
artifact records are reused when the requested version text matches their stored key, then made
available to equivalent versions.

After upgrading, nab may need to download source archives again even if an older version cached
them. If an offline resolve reports missing source metadata, run the same command without
`--offline` once before trying offline again.

A listing body is stored as PEP 691 JSON; when the index answers in PEP 503 HTML the stored body is
nab's own JSON rendering of the page. An index pinned to one `serialization` gets its own listing
directories, since the stored body records nothing about which form it came from.

### Isolated builds

Nab resolves build requirements using the configured indexes and the same index cache as the outer
resolve. It verifies cached wheel bytes against the current artifact hash before installing them
into a fresh build environment. The backend still runs. Local wheels are read from their declared
paths. Use `--no-cache` to disable both index and wheel reuse.

For a wheel that installs into one library directory and supplies SHA-256 hashes in `RECORD`, nab
can reuse its unpacked files. It checks each file against the selected wheel during installation. If
a cached file is missing or damaged, nab reinstalls from the wheel. If the wheel's own hashes are
stale, nab records the hashes of the files it installed and skips caching them.

Each build gets private files. On Linux, nab uses copy-on-write clones when the filesystem and
interpreter support them. Otherwise it copies the files. Clearing the cache leaves active builds
usable. Wheels that generate scripts or install files outside the library use the regular wheel
installer.

### Source checkouts

A declared VCS or archive source (see [Dependency sources](dependency-sources.md)) fills a bucket of
its own:

| Bucket        | Holds                                                     |
| ------------- | --------------------------------------------------------- |
| `vcs-v1/`     | a shallow clone, at `vcs-v1/vcs/<repo key>/<commit sha>/` |
| `archive-v2/` | an extracted archive, at `archive-v2/<archive digest>/`   |

Both store upstream files independently of the index. Their bucket versions let nab retire trees
whose reuse rules have changed.

Resolves ignore the older unversioned `vcs/` and `archive/` buckets, while `nab cache clear`
continues to remove them. Under `--no-cache` there is no root to write to, so the run materialises
source trees in a temporary directory and discards them at the end.

## Parsed-listing accelerator

Turning a listing body into records means a JSON decode plus wheel and sdist filename parsing, which
a warm resolve would otherwise repeat on every run.

```text
listing body + policy digest
            |
            v
      parsed records
            |
            v
     warm resolve input
```

On a cache hit, nab reads the parsed listing from `simple-parsed-v2/` without opening the raw
response body. If the entry has expired, a `304 Not Modified` response from the original page lets
nab reuse those records.

Nab can save a package’s file filters in a `.filters` record for the remote index that supplied its
listing. Fresh locks reuse the candidate files for the same target, distribution policy, upload
cutoff and release range. A different platform can reuse a filter when both platforms accept every
wheel that passed the other filters. For wheels that differ between targets, nab can keep earlier
target filters within a budget based on the number of files in the source listing. A changed page
requires a fresh filter. The resolver still checks dependency metadata and chooses versions for the
current project. An error report can read all the original files, including wheels that none of the
targets can install.

### When a parsed listing is rebuilt

Nab compares the parsed listing's `body_digest` and response URL with the raw listing's `.policy`
record. If the body changes, nab parses it again. A redirect also requires a new listing because
relative file URLs now resolve against a different page.

Nab rebuilds corrupt parsed records and records written by a different nab build from the raw body
on disk.

### Sharing across interpreters

Python interpreters that share a cache can read the same JSON records. When nab reads no files from
a listing, it keeps only the raw response. An empty parsed record would lose information about file
formats nab could not read.
