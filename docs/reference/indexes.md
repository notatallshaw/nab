# Indexes

Nab checks the indexes in `[[tool.nab.indexes]]` in order. The first index that lists a package
supplies its releases. To choose an index for a specific package, see
[Lock with multiple indexes](../how-to/multi-index.md).

When `[[tool.nab.indexes]]` is omitted entirely, nab defaults to a single PyPI entry.

For HTTP Basic authentication, nab accepts a username and password in the index URL. Listing errors
show the endpoint with the username and password removed.

<a name="index-serialization"></a>

## Serialization

| `serialization`       | Response accepted from an HTTP index |
| --------------------- | ------------------------------------ |
| `negotiate` (default) | JSON or HTML                         |
| `json`                | JSON                                 |
| `html`                | HTML                                 |

For example, negotiate with PyPI and request HTML from a private mirror:

```toml
[[tool.nab.indexes]]
name = "pypi"
url = "https://pypi.org/simple/"

[[tool.nab.indexes]]
name = "internal"
url = "https://packages.example.com/simple/"
serialization = "html"
```

Nab requests the selected format through the
[Simple repository API](https://packaging.python.org/en/latest/specifications/simple-repository-api/).
If the index returns another format or HTTP 406, nab fails the resolve without trying the next
index.

nab caches listings separately for each `serialization` setting.

`serialization` is not settable on a `file://` index, `"negotiate"` included. A local index is read
from disk with no `Accept` negotiation, so the key is rejected. When a local HTML page lists both
local files and HTTP links, nab lists the local files first to break ties between otherwise equally
ranked artifacts.

Nab reads Simple API version 1 pages. An unversioned page is treated as version 1.0. A newer minor
version produces a warning. A higher major version stops the lock, even if another configured index
has the package.

Nab checks HTML pages when it downloads them. Listings cached by older releases contain the file
records without the original HTML version tag. That tag can be checked the next time Nab downloads
the page.

### HTML limitations

Pinning `html` gives up the extra data PEP 700 defines for the JSON listing. Two of those losses
matter:

- HTML has no standard upload-time field. Nab reads the non-standard `data-upload-time` attribute on
  both HTTP and local HTML pages. A cutoff excludes remote files with no reported time.
  [Files on disk remain eligible](reproducibility.md#fixed-upload-cutoffs).
- HTML pages publish file hashes in URL fragments. If a wheel has only an MD5 hash,
  `--format pylock` and `--format requirements` report a missing hash.
  `--format requirements-without-hashes` can still write the version pin.
