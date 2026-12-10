# Index cache

Import `OnDiskCache`, `NullCache` and the `CacheBackend` protocol from `nab_index.cache`. The cached
Simple API client uses these interfaces for listings, metadata and archive records.
`nab_index.cache.dependency_inputs` stores declarations read from a specific source archive so
resolves can reuse them without extracting the archive again.

| Module                                      | Responsibility                                                                                     |
| ------------------------------------------- | -------------------------------------------------------------------------------------------------- |
| `_store.py`, `_backend.py`                  | Name and manage disk records and define the interface used by clients.                             |
| `_policy.py`                                | Store freshness, the final page URL, the ETag and the body digest.                                 |
| `_records.py`                               | Write checksummed records and capture the checked reads needed to replay a lock.                   |
| `_parsed_listing.py`, `prepared_listing.py` | Reuse parsed files and target filters only while their source records still match.                 |
| `_sdist.py`                                 | Read source archive metadata, including older records that would cost another download to replace. |

Import `PreparedListingCache` from `nab_index.cache.prepared_listing` to reuse the file filters for
a resolve. The disk cache can open and read records without loading the file selection code.

Record buckets carry format versions. Bump the affected version when a reader can no longer reuse
existing records. The
[cache storage reference](https://nab.readthedocs.io/en/stable/reference/cache-storage.html)
describes the on-disk layout.
