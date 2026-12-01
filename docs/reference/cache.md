# On-disk cache

nab caches PyPI Simple-API responses and wheel metadata on disk so a repeated resolve reuses what it
already fetched. The root defaults to `~/.cache/nab` (or `$XDG_CACHE_HOME/nab`); `--cache-dir` and
`--no-cache` override it, and `--offline` serves from it without any network. Inspect and reset it
with [`nab cache`](cli.md).

## Layout

Each record nab writes is one file under a versioned bucket directory. Bumping a bucket's version
suffix retires the old records: the stale directory is harmless and `nab cache clear` reclaims it.
Older `sdist-v2/` and `sdist-v1/` records are carried forward when the current bucket misses.

| Bucket               | Holds                                                      |
| -------------------- | ---------------------------------------------------------- |
| `simple-v5/`         | the Simple-API listing body and a `.policy` sidecar        |
| `simple-parsed-v2/`  | the parsed listing and reusable target file filters        |
| `simple-neg-v1/`     | a short-lived record that a name returned a 404            |
| `metadata-v2/`       | PEP 658 metadata and recovered wheel `METADATA`, immutable |
| `build-metadata-v1/` | generated metadata for opted-in source builds              |
| `build-wheels-v1/`   | verified wheel downloads for isolated builds               |
| `sdist-v3/`          | an sdist's `PKG-INFO` and `pyproject.toml`, immutable      |
| `sdist-v2/`          | the retired binary records                                 |
| `sdist-v1/`          | the same records in the retired JSON format                |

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

### Source checkouts

A declared VCS or archive source (see [Dependency sources](dependency-sources.md)) fills a bucket of
its own:

| Bucket        | Holds                                                     |
| ------------- | --------------------------------------------------------- |
| `vcs-v1/`     | a shallow clone, at `vcs-v1/vcs/<repo key>/<commit sha>/` |
| `archive-v2/` | an extracted archive, at `archive-v2/<archive digest>/`   |

Both hold upstream files rather than nab records and are not keyed per index. Their bucket versions
let nab retire trees whose reuse rules have changed.

Resolves ignore the older unversioned `vcs/` and `archive/` buckets, while `nab cache clear`
continues to remove them. Under `--no-cache` there is no root to write to, so the run materialises
source trees in a temporary directory and discards them at the end.

## Freshness

A listing follows a small subset of RFC 9111. The `.policy` sidecar records when the body was
fetched and its `max-age`.

A fresh entry is served directly. Nab sends `If-None-Match` when a stale entry records both the
original page URL and a usable ETag. A `304 Not Modified` from that page refreshes the cached
listing. If a redirect now leads to a different page, Nab fetches its body even if it uses the same
ETag.

A listing marked `no-cache` or `no-store` gets no freshness window. Each online read revalidates it
unless an [assume-fresh-seconds](package-policy.md) setting still covers it.

Metadata and sdist records are immutable: cached once, never revalidated. A 404 is remembered
briefly so a repeated lookup of an absent name is answered from cache, offline included. One the
index marks `no-cache` or `no-store` gets no window either, so an online repeat asks the index again
while offline still answers from the record.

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

The `simple-parsed-v2/` bucket stores those records so a warm hit rehydrates them and never reads
the large raw body. A stale entry is served the same way once the original page answers
`304 Not Modified`, since that confirms the body the blob is bound to.

Nab can save a package’s file filters in a `.filters` record for the remote index that supplied its
listing. Fresh locks reuse the candidate files for the same target, distribution policy, upload
cutoff and release range. A different platform can reuse a filter when both platforms accept every
wheel that passed the other filters. For wheels that differ between targets, nab can keep earlier
target filters within a budget based on the number of files in the source listing. A changed page
requires a fresh filter. The resolver still checks dependency metadata and chooses versions for the
current project. An error report can read all the original files, including wheels that none of the
targets can install.

### When a parsed listing is rebuilt

Each parsed blob is bound to the exact body it came from by a `body_digest` that the `.policy` also
carries. On a hit the digests and response page URLs are compared. A body or page change invalidates
the blob and forces a rebuild from the raw body.

A redirect to a different page requires a new listing. Its relative file URLs resolve against the
new page. A blob is also rebuilt when it was written by a different nab build, or is corrupt.

The raw body remains authoritative. The accelerator is a derived copy, and a rebuild reparses the
body on disk.

### Sharing across interpreters

Blobs are stored as JSON, so one entry serves every interpreter sharing the cache. A listing nab
reads no files from gets no blob, since an empty one could never be served: only the raw body
records whether the page held formats nab cannot read.

## Verifying and clearing

```bash
nab cache dir
nab cache verify
```

`nab cache verify` walks the record buckets read-only and lists on stdout every entry that will not
parse, including a parsed blob that is not decodable. It also lists any directories it could not
read, checks the remaining directories and exits 1 if it found a problem.

For build wheels it checks the stored checksum. The next build also checks the artifact hash in the
current resolution before installing the wheel.

It checks current record checksums and payload structure, not freshness: a stale-but-valid parsed
blob is not corrupt, since the digest binding retires it at read time. Clones and extracted archives
hold no nab records, so `verify` skips them.

Use `nab cache clear KIND` to remove one kind of cached data, including its older bucket versions.

| Kind                | Data removed                                             |
| ------------------- | -------------------------------------------------------- |
| `all` (default)     | All cached data, including clones and extracted archives |
| `archive`           | Extracted direct archives                                |
| `build-metadata`    | Metadata from source builds                              |
| `build-wheels`      | Wheel downloads for isolated builds                      |
| `dependency-inputs` | Cached dependency declarations from source archives      |
| `metadata`          | Wheel metadata                                           |
| `sdist`             | Source distribution records                              |
| `simple`            | Raw and parsed index listings and cached misses          |
| `vcs`               | Repository clones                                        |

`verify` and `clear` both refuse a root that does not look like a nab cache and never follow a
symlink out of it.

## Cache write failures

If the filesystem reports a cache write failure, nab warns once and continues index fetches without
storing that record. Existing readable records can still be used. Cloning a VCS source or extracting
an archive requires a writable cache directory and fails without one.

Set `cache = false` in `nab.toml` or `NAB_CACHE=false` to disable cache use by default. The CLI
cache flags override those sources.
