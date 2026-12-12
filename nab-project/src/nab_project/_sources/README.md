# Declared source trees

The fetch coordinator uses this package for local directories, VCS checkouts, and archive URLs
declared as package sources.

- `materialize.py` locates the source tree and reads its metadata. The build policy controls whether
  it may invoke a backend for dynamic fields. Builds use a disposable copy of a cached tree.
- `archive.py` verifies declared hashes before unpacking archives. It publishes completed trees and
  records which hashes were checked so an offline resolve can reuse a verified tree.
