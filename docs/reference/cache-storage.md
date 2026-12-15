# Cache storage

To inspect or clear cached data, see [on-disk cache commands](cache.md#verifying-and-clearing).

## Layout

Versioned bucket directories group entries by record type.

| Bucket                      | Holds                                                      |
| --------------------------- | ---------------------------------------------------------- |
| `simple-v5/`                | the listing body and the policy for a listing or 404       |
| `simple-parsed-v2/`         | the parsed listing and reusable target file filters        |
| `metadata-v2/`              | PEP 658 metadata and recovered wheel `METADATA`, immutable |
| `build-metadata-v1/`        | generated metadata for opted-in source builds              |
| `build-wheels-v1/`          | verified wheel downloads for isolated builds               |
| `build-wheels-unpacked-v1/` | unpacked library files for isolated builds                 |
| `sdist-v3/`                 | sdist metadata and verified archives for source builds     |
| `dependency-inputs-v1/`     | dependency declarations read from source archives          |
| `lock-results-v1/`          | saved PEP 751 results from eligible registry-only resolves |
| `vcs-v1/`                   | repository checkouts                                       |
| `archive-v2/`               | extracted direct archives                                  |

Each dependency-input record holds one declaration file. Nab keys it by the archive hash and the
file's relative path. `nab cache verify` checks that identity and the content checksum.

### Index records

Each package has one `.policy` file per index and serialization. A 404 replaces an expired listing's
policy. The next listing replaces the 404 in the same file.

Response records carry a format marker and a SHA-256 checksum. Nab replaces files atomically and
rejects incomplete or changed records on read. After an abrupt shutdown, nab may need to rebuild or
refetch an entry.

Index response records are keyed per index, so two indexes never share an entry. Enabling
[`cache-built-metadata`](package-policy.md#cache-built-metadata) also caches the backend's validated
PEP 517 metadata for eligible hashed source archives. Declared
[VCS and archive sources](dependency-sources.md#repeatable-source-builds) can opt into the same
cache.

When a build needs an index source archive, nab saves the download if the index supplies a supported
hash. On later online builds, nab checks the cached bytes against the current hash before using
them. The backend still runs unless you opt into metadata reuse. Source archives can be large. Run
`nab cache clear sdist` to remove them and their cached metadata.

For the same archive URL, equivalent versions such as `1` and `1.0` share an sdist record. If an
offline resolve reports missing source metadata, run the same command without `--offline` once
before trying offline again.

A listing body is stored as PEP 691 JSON; when the index answers in PEP 503 HTML the stored body is
nab's own JSON rendering of the page. An index pinned to one `serialization` gets its own listing
directories, since the stored body records nothing about which form it came from.

### Isolated builds

Nab resolves build requirements using the configured indexes and the same index cache as the outer
resolve. It verifies cached wheel bytes against the current artifact hash before installing them
into a fresh build environment. The backend still runs. Local wheels are read from their declared
paths. Use `--no-cache` to disable both index and wheel reuse.

With `--offline`, nab can install build requirements from cached index records and verified wheels.
If a required record or wheel is missing, rerun the build online.

For a wheel that installs into one library directory and supplies SHA-256 hashes in `RECORD`, nab
can reuse its unpacked files. It checks each file against the selected wheel during installation. If
a cached file is missing or damaged, nab reinstalls from the wheel. If the wheel's own hashes are
stale, nab records the hashes of the files it installed and skips caching them.

Each build gets private files. On Linux, nab uses copy-on-write clones when the filesystem and
interpreter support them. Otherwise it copies the files. Clearing the cache leaves active builds
usable. Wheels that generate scripts or install files outside the library use the regular wheel
installer.

### Source checkouts

A declared [VCS or archive source](dependency-sources.md) has a cache entry keyed by its revision or
digest.

| Source  | Cache entry                           |
| ------- | ------------------------------------- |
| VCS     | `vcs-v1/vcs/<repo key>/<commit sha>/` |
| Archive | `archive-v2/<archive digest>/`        |

Both store upstream files independently of the index.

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

Nab stores file selections in a `.filters` record for the remote index that supplied the listing.
When nearly all files qualify, nab can save their positions in the parsed listing. For smaller
selections it stores the selected files together so it can skip decoding the rest. Reuse depends on
the page and on how nab selects files.

- The same target, distribution policy, upload cutoff, and release range can reuse the saved
  selection.
- Across platforms, nab can reuse a selection when both admit every wheel that meets the other
  filters.
- Nab limits how many earlier selections it keeps according to the number of files in the listing.

When the page changes, nab filters its files again. The resolver checks dependency metadata and
chooses versions for the current project on each run. Diagnostics can inspect the complete listing,
including files excluded by the saved selection.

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
