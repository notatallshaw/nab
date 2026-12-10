"""Python package resolver built on the nab resolver core.

Supported imports:

    nab_project.build_backend  project_metadata
    nab_project.diagnostics  ResolutionMessage
    nab_project.lockfile.builder  ArtifactMemo, build_target_lock,
        collect_dependency_requirements, read_lockfile_anchor
    nab_project.lockfile.check  check_saved_lock, can_reuse_saved_lock,
        can_reuse_pylock_document
    nab_project.lockfile.errors  DivergentBaseDependencyError, LockValidationError,
        MissingHashError, MissingSdistError, MissingVcsCommitError,
        UnsoundSimplificationError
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
    nab_project.lockfile.pylock  build_pylock, render_lock, write_lock
    nab_project.lockfile.requirements  write_requirements_with_hashes,
        write_requirements_without_hashes
    nab_project.lockfile.disjointness  DisjointnessError
    nab_project.lockfile.validate  InvalidLockfileError, LockfileSyntaxError,
        RootRequirement, check_locked, resolve_dependency_references
    nab_project.download  run_download
    nab_project.fetch.coordinator  FetchCoordinator
    nab_project.inputs  ResolveInputs
    nab_project.resolve  ProjectFetchPort, ResolveBatch, ResolveResult, TargetResult,
        resolve_for_targets, resolve_with_coordinator
    nab_project.project_input.dependencies  dependency_input_requirements
    nab_project.project_input.document  InputFormat, read_input_document
    nab_project.project_input.errors  InputChangedError, ScriptMetadataError
    nab_project.project_input.plan  InstallContexts, ProjectPlan, ResolveFork,
        active_group_names, complete_project_requirements,
        inputs_for_build_requirements, plan_project_inputs
    nab_project.project_input.prepared  LocalInputSnapshot, PreparedProjectInput
    nab_project.project_input.pyproject  MissingProjectTableError,
        build_system_requires, dependency_groups, project_dependencies,
        project_name, project_optional_dependencies
    nab_project.project_input.script  ScriptMetadata, read_script_metadata
    nab_project.project_input.sources  DependencySourceReader
    nab_project.project_input.workspace  WorkspaceConfig, WorkspaceDiscoveryError,
        discover_workspace_root, merge_workspace_local_sources, read_workspace_config,
        workspace_local_sources
    nab_project.toml_io  load_path, require_table
    nab_project.toml_writer  dumps, dumps_value
"""
