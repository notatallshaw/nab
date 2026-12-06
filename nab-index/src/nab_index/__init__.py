"""PyPI Simple-API client, on-disk cache and source URL utilities.

Supported imports:

    nab_index.archive.extract  extract_sdist_archive
    nab_index.archive.files  read_archive_files, source_relative_path
    nab_index.archive.sdist  read_sdist_metadata, verify_sdist_hash
    nab_index.cache  CacheBackend, CachePolicy, NullCache, OnDiskCache
    nab_index.cache.dependency_inputs  read_text, write_text
    nab_index.cache.prepared_listing  PreparedListing, PreparedListingCache
    nab_index.http.httpx  HttpxAsyncTransport
    nab_index.http.httpx2  Httpx2AsyncTransport
    nab_index.http.transport  AsyncHttpTransport, HttpResponse, IDENTITY_HEADERS,
                              IdleClosableTransport, JsonValue, TunedHttpTransport,
                              prefetch_settings_for_backend, raise_unless_ok
    nab_index.http.urllib3  Urllib3AsyncTransport
    nab_index.multi_index  IndexConfig
    nab_index.urls  strip_userinfo
    nab_index.vcs  prepare_clone
"""
