# VCS checkouts

`prepare_clone()` materializes a source tree for an admitted VCS request. Request and result types
live in `nab_provider.sources.vcs_request`. URL admission stays in `nab-provider`.

| Module               | Responsibility                                                                                                                           |
| -------------------- | ---------------------------------------------------------------------------------------------------------------------------------------- |
| `_checkout.py`       | Resolve Git refs, stage checkouts and reuse complete trees by repository and pinned revision. Route Mercurial requests to their backend. |
| `_mercurial.py`      | Pull and check out a pinned changeset with an isolated Mercurial process.                                                                |
| `_hg_no_redirect.py` | Supply the redirect policy to the Mercurial HTTPS subprocess.                                                                            |

Each backend leaves its completion marker inside its own repository directory. The cache only reuses
a tree once its checkout is complete.
