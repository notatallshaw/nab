# nab-index

Fetch package listings and metadata from Python package indexes. This package implements the PyPI
Simple API and caches responses on disk for [`nab-project`](https://pypi.org/project/nab-project/)
and [`nab`](https://pypi.org/project/nab/).

Install `nab-index` for local wheelhouses or a client that uses your own HTTP transport. The base
package requires only `packaging`. Install `nab-index[urllib3]` for the urllib3 transport, or
`nab-index[httpx]` or `nab-index[httpx2]` for an HTTPX backend.

It provides:

- An asynchronous HTTP interface with optional `urllib3`, `httpx` and `httpx2` backends.
- A Simple-API client with JSON and HTML decoders.
- A disk cache for project listings and file metadata responses.
- A multi-index router (ordered named indexes plus per-package overrides that pin a package to one
  index).
- A small VCS clone helper used by the higher-level VCS policy.

## When to use it

Use `nab-index` if you need a typed PyPI Simple-API client with an on-disk cache. Most users want
[`nab`](https://pypi.org/project/nab/) instead.

The API is experimental. Pin an exact version when embedding it.

The HTTP backends live under `nab_index.http`. Import the urllib3 adapter with
`from nab_index.http.urllib3 import Urllib3AsyncTransport`.

Import the disk cache from `nab_index.cache`. See the
[cache storage reference](https://nab.readthedocs.io/en/stable/reference/cache-storage.html) for the
on-disk format and how parsed listings are reused.
