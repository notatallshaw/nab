"""PyPI Simple-API client, on-disk cache and source URL utilities.

Supported imports:

    nab_index.archive.extract  extract_sdist_archive
    nab_index.archive.files  read_archive_files, source_relative_path
    nab_index.archive.sdist  read_sdist_metadata, verify_sdist_hash
    nab_index.cache  CacheBackend, CachePolicy, NullCache, OnDiskCache
    nab_index.cache.dependency_inputs  read_text, write_text
    nab_index.cache.prepared_listing  PreparedListing, PreparedListingCache
    nab_index.file_urls  is_file_url, parse_file_url
    nab_index.http.httpx  HttpxAsyncTransport
    nab_index.http.httpx2  Httpx2AsyncTransport
    nab_index.http.transport  AsyncHttpTransport, HttpResponse, IDENTITY_HEADERS,
                              IdleClosableTransport, TunedHttpTransport,
                              prefetch_settings_for_backend, raise_unless_ok
    nab_index.http.urllib3  Urllib3AsyncTransport
    nab_index.simple.cached  CachedAsyncSimpleClient, ParsedCacheStats,
                             SdistArchiveHold, read_fresh_listing
    nab_index.simple.client  AsyncSimpleClient
    nab_index.simple.listing  ListingDiagnostics, ListingResult
    nab_index.simple.local  LocalIndexClient, UnreadableLocalIndexError
    nab_index.simple.routing  IndexClient, MultiIndexClient
    nab_index.urls  strip_userinfo
    nab_index.vcs  prepare_clone
    nab_index.wheel.metadata  read_wheel_metadata, wheel_metadata_member
    nab_index.wheel.range  RangeCapabilityMemo
"""
