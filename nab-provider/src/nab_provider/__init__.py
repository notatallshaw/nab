"""Python packaging rules and candidates for the generic resolver.

Supported imports:

    nab_provider.declarations  DependencyDeclaration
    nab_provider.diagnostics  Diagnostic, ResolutionMessage
    nab_provider.errors  HttpError, UnserveableUrlError
    nab_provider.ranges  VersionRange
    nab_provider.fetch_port  FetchPort, RangeMetadataResult, RangeOutcome
    nab_provider.index.config  DEFAULT_INDEX_NAME, DEFAULT_INDEX_URL, IndexConfig,
        SimpleSerialization
    nab_provider.index.files  DistFile, SdistFile, WheelFile, defer_hashes,
        defer_sidecar_hash, rehydrated_sdist, rehydrated_wheel, release_wheel_payload
    nab_provider.index.hashes  ACCEPTED_HASH_ALGORITHMS, parse_hash_table,
        select_artifact_hash, sidecar_hash
    nab_provider.index.listing  ListingDiagnostics, ListingResult
    nab_provider.index.snapshot  FileFilterCounts, FileFilterKey, FileFilterResult,
        ListingSnapshot
    nab_provider.index.store  InMemoryIndex, PendingKey, WheelMetadataContext,
        sdist_artifact_key
    nab_provider.provider  ListingFilterCache, Provider
    nab_provider.stats  ProviderStats
    nab_provider.target  ResolveTarget
    nab_provider.environment  classify_dependency, marker_environment
    nab_provider.requirements_file  expand_project_requirements
    nab_provider.sources.vcs_request  VcsClone, VcsCloneError, VcsRequest
    nab_provider.yanked.files  YankedListing, YankedSdistFile, YankedWheelFile,
        append_yanked_file, mark_yanked
    nab_provider.yanked.search  YankSearchProvider
"""
