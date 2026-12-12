# Declared sources

`model.py` describes local checkouts, VCS sources, and archives. Its request and result records
carry the data the provider and fetch host exchange when they prepare a source.

`archive.py` and `vcs_request.py` parse direct URLs. `vcs_admission.py` checks the configured
scheme, repository, and ref policy before a clone can run. Both URL parsers use `subdirectory.py` to
interpret the source subdirectory against POSIX and Windows path rules.

The fetch host materializes sources. The index package operates the clone and archive readers, and
the project package manages the source tree and backend build.
