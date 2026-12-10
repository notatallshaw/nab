# Provider internals

`listings/` filters available files and schedules metadata reads. `metadata_resolver.py` reads and
classifies dependencies from the selected artifact, and `extras.py` handles requests for optional
dependencies.

`sources.py` makes a declared local, archive, or VCS source available as a candidate.
`build_remote.py` selects an sdist when metadata needs a build. Both delegate the file operations to
the host's fetch port.

`lookahead.py` turns metadata conflicts into solver clauses. `priority.py` orders the packages that
the solver considers next.
