"""Python packaging rules and candidates for the generic resolver.

Supported imports:

    nab_provider.declarations  DependencyDeclaration
    nab_provider.diagnostics  Diagnostic, ResolutionMessage
    nab_provider.errors  HttpError, UnserveableUrlError
    nab_provider.ranges  VersionRange
    nab_provider.records  IndexConfig
    nab_provider.target  ResolveTarget
    nab_provider.environment  classify_dependency, marker_environment
    nab_provider.requirements_file  expand_project_requirements
    nab_provider.vcs_request  VcsClone, VcsCloneError, VcsRequest
    nab_provider.yanked.files  YankedListing, YankedSdistFile, YankedWheelFile,
        append_yanked_file, mark_yanked
    nab_provider.yanked.search  YankSearchProvider
"""
