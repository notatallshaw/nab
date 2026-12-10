"""Python package resolver built on the nab resolver core.

Supported imports:

    nab_project.pyproject_files  MissingProjectTableError
    nab_project.input_source  InputFormat, InputChangedError, ScriptMetadataError,
        read_input_document
    nab_project.prepared_input  PreparedProjectInput
    nab_project.script_metadata  ScriptMetadata, read_script_metadata
    nab_project.build_backend  project_metadata
    nab_project.diagnostics  ResolutionMessage
    nab_project.lockfile.builder  ArtifactMemo, build_target_lock,
        collect_dependency_requirements, read_lockfile_anchor
    nab_project.lockfile.check  check_saved_lock, can_reuse_saved_lock,
        can_reuse_pylock_document
    nab_project.lockfile.errors  LockValidationError, MissingHashError,
        MissingSdistError, MissingVcsCommitError
    nab_project.lockfile.evidence  snapshot_inputs, selection_inputs_digest,
        content_digest, make_validation_record, validation_digest, VALIDATION_VERSION,
        LockConsistencyError
    nab_project.lockfile.model  LockInput, Provenance, TargetLock, drop_workspace_pins,
        format_package_count, package_metadata_override_records, summarize_lock
    nab_project.lockfile.native.identity  native_project_identity
    nab_project.lockfile.native.pdm  write_pdm_lock
    nab_project.lockfile.native.poetry  write_poetry_lock
    nab_project.lockfile.native.uv  read_uv_packages, write_uv_lock
    nab_project.lockfile.policy  LockPolicy
    nab_project.lockfile.preferences  LockPreferences, SavedPreferences,
        read_lock_preferences, read_lockfile_packages
    nab_project.lockfile.pylock  DivergentBaseDependencyError, build_pylock,
        render_lock, write_lock
    nab_project.lockfile.requirements  write_requirements_with_hashes,
        write_requirements_without_hashes
    nab_project.lockfile.disjointness  DisjointnessError
    nab_project.lockfile.validate  InvalidLockfileError, LockfileSyntaxError,
        RootRequirement, check_locked, resolve_dependency_references
    nab_project.download  run_download
    nab_project.inputs  ResolveInputs
    nab_project.resolve  ResolveBatch, ResolveResult, TargetResult, resolve_for_targets,
        plan_project_inputs, complete_project_requirements
    nab_project.dependency_inputs  dependency_input_requirements
    nab_project.dependency_sources  DependencySourceReader
    nab_project.toml_writer  dumps, dumps_value
"""
