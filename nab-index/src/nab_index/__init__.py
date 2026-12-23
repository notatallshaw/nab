"""PyPI Simple-API client, on-disk cache and source URL utilities.

Supported imports:

    nab_index.artifacts  intern_version, sdist_artifact_key
    nab_index.digest  is_hex_digest
    nab_index.errors  HttpError, IndexAccessError, MalformedSimpleResponseError,
                      MetadataHashMismatchError, SdistHashMismatchError,
                      SerializationMismatchError,
                      UnserveableUrlError, UnsupportedWheelError, WheelHashMismatchError
    nab_index.fetch  PrefetchSettings, RangeMetadataResult, RangeOutcome
    nab_index.metadata  metadata_header_block, requires_python_header
    nab_index.simple.config  DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL, IndexConfig,
                             SimpleSerialization
    nab_index.simple.files  DistFile, SdistFile, WheelFile, defer_hashes,
                            defer_sidecar_hash, rehydrated_sdist, rehydrated_wheel,
                            release_wheel_payload, with_requires_python
    nab_index.simple.hashes  ACCEPTED_HASH_ALGORITHMS, parse_hash_table,
                             select_artifact_hash, sidecar_hash
    nab_index.simple.listing  ListingDiagnostics, ListingResult
    nab_index.simple.snapshot  FileFilterCounts, FileFilterKey, FileFilterResult,
                               ListingSnapshot
    nab_index.simple.yanked  YankedListing, YankedSdistFile, YankedWheelFile,
                             append_yanked_file, mark_yanked
    nab_index.subdirectory  decode_subdirectory, subdirectory_escapes
    nab_index.vcs_request  FULL_GIT_SHA_RE, VcsClone, VcsCloneError, VcsRequest,
                           is_mercurial_node, mercurial_transport
    nab_index.archive.extract  extract_sdist_archive
    nab_index.archive.files  read_archive_files, source_relative_path
    nab_index.archive.sdist  read_sdist_metadata, verify_sdist_hash
    nab_index.cache  CacheBackend, CachePolicy, NullCache, OnDiskCache
    nab_index.cache.dependency_inputs  read_text, write_text
    nab_index.cache.prepared_listing  PreparedListing, PreparedListingCache
    nab_index.file_urls  is_file_url, parse_file_url
    nab_index.http.httpx  HttpxAsyncTransport
    nab_index.http.httpx2  Httpx2AsyncTransport
    nab_index.http.transport  AsyncHttpTransport, DeferredHttpTransport, HttpResponse,
                              IDENTITY_HEADERS, IdleClosableTransport,
                              TunedHttpTransport, prefetch_settings_for_backend,
                              raise_unless_ok
    nab_index.http.urllib3  Urllib3AsyncTransport
    nab_index.simple.cached  CachedAsyncSimpleClient, ParsedCacheStats,
                             SdistArchiveHold, read_bound_listing, read_fresh_listing
    nab_index.simple.client  AsyncSimpleClient
    nab_index.simple.local  LocalIndexClient, UnreadableLocalIndexError
    nab_index.simple.routing  IndexClient, MultiIndexClient
    nab_index.urls  strip_userinfo
    nab_index.vcs  prepare_clone
    nab_index.wheel.metadata  read_wheel_metadata, wheel_metadata_member
    nab_index.wheel.range  WheelRangeReader
"""
