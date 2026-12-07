# Fetching distributions

Import `FetchCoordinator` from `nab_project.fetch.coordinator`. It runs index I/O on a worker thread
and publishes listings, metadata and archive results in the provider's in-memory index. Use it as a
context manager to drain accepted requests and close the transport.

- `coordinator.py` owns submissions, cache reads, index I/O and worker shutdown.
- `indexes.py` selects indexes and cache namespaces. Package routes map names to index names.
- `_prefetch.py` combines prefetch settings and selects eligible metadata sidecars.
- `_requests.py` defines the records sent to the worker.
