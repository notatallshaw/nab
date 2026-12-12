# Provider listings

These helpers turn the fetch port's published files into candidates for one target.

| Module                                      | Responsibility                                                                                  |
| ------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| `filtering.py`                              | Read the listing and apply distribution, Python, upload-time, and wheel-tag policy.             |
| `cache.py`                                  | Keep prepared filters and diagnostics with the listing page shared by targets of one resolve.   |
| `candidate_views.py` and `record_counts.py` | Reuse target-specific views and count files in candidate ranges.                                |
| `diagnostics.py`                            | Explain which rules refused the available files and which settings can change that outcome.     |
| `prefetch.py`                               | Request likely listings and metadata and decode prefetched sidecars when the solver needs them. |

`Provider` owns the state for one target. The fetch port owns network requests and publishes their
results in the shared index store. The look-ahead scan requests one batch ahead so the next fetch
overlaps the current wait.

`ProviderStats` in `nab_provider.stats` owns the counters. A filter cache hit applies the original
filter's increments to the current target. A diagnostic restores the counters it observed before
walking the listing.
