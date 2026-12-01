# On-disk cache

nab caches PyPI Simple-API responses and wheel metadata on disk so a repeated resolve reuses what it
already fetched. The root defaults to `~/.cache/nab` (or `$XDG_CACHE_HOME/nab`); `--cache-dir` and
`--no-cache` override it, and `--offline` serves from it without any network. Inspect and reset it
with [`nab cache`](cli.md).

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
blob is not corrupt, since the digest binding retires it at read time. Nab checks unpacked
build-wheel files during installation. `verify` skips those files, clones and extracted source
archives.

Use `nab cache clear KIND` to remove one kind of cached data, including its older bucket versions.

| Kind                | Data removed                                             |
| ------------------- | -------------------------------------------------------- |
| `all` (default)     | All cached data, including clones and extracted archives |
| `archive`           | Extracted direct archives                                |
| `build-metadata`    | Metadata from source builds                              |
| `build-wheels`      | Downloaded wheels and unpacked files for isolated builds |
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

For the directory layout and parsed index records, see [cache storage](cache-storage.md).
