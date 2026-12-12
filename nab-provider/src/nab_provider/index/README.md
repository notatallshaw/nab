# Index data

These records connect the index clients, fetch coordinator, and provider.

| Module                     | Responsibility                                                           |
| -------------------------- | ------------------------------------------------------------------------ |
| `config.py`                | Index names, URLs, and Simple API format selection.                      |
| `files.py` and `hashes.py` | Represent distribution files and decode their published digests.         |
| `json_values.py`           | Type the raw JSON values shared with index response and cache readers.   |
| `listing.py`               | Return files and availability from the same index lookup.                |
| `snapshot.py`              | Keep one listing's complete file records and target-filter results.      |
| `store.py`                 | Publish fetched listings, metadata, and errors to waiting resolver work. |

The index client parses response and disk-cache formats. The fetch coordinator publishes its answers
through the provider's store. An empty listing keeps the report from its lookup so the provider can
explain why it has no candidates.

Pending keys include the operation and package, with a version or URL for artifact work. The store
publishes the result before waking callers waiting on that key.
