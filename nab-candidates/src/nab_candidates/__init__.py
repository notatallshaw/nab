"""Select compatible Python package files and explain why a yanked file was chosen.

Supported imports:

    nab_candidates.resolution      CandidateResolution, CandidateSelection
    nab_candidates.release_search  PythonFileResolution
    nab_candidates.file_search     CandidateCatalogue, FileSearchProvider,
                                   CatalogueAdmission, CandidateTokens, FileMetadataKey,
                                   YankAdmissionKey, FileSearchKey
    nab_candidates.versions        VersionCandidateCatalogue, VersionCandidate,
                                   VersionCandidateMetadata, is_pin
    nab_candidates.admission       DependencyMetadata,
                                   AdmissionCatalogue, YankAdmissionSearch,
                                   AdmissionScope, AdmissionStatus,
                                   IncompleteAdmissionError, UnavailableMetadataError
    nab_candidates.lookahead       DecisionConflict, RangeConflict,
                                   find_dependency_conflict, queue_blocker,
                                   scan_release_batch, LOOKAHEAD_ABORT_THRESHOLD,
                                   MAX_FORCE_BACKTRACKS_PER_PACKAGE
    nab_candidates.records         CandidateIdentity, Record, HashableRecord,
                                   record_fields, replace_record
"""
