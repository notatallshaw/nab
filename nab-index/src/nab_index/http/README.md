# HTTP transport

This package sends requests and returns buffered responses. Index listing, artifact and cache policy
live in the parent package.

| Module                          | Responsibility                                                                                           |
| ------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `transport.py`                  | Define transport contracts and defer connection setup until the first request.                           |
| `urllib3.py`                    | Run blocking requests in worker threads and own a connection pool per thread.                            |
| `httpx.py`, `httpx2.py`         | Own the optional async clients. HTTPX2 loads its backend and creates a client on the first request.      |
| `_optional.py`                  | Check that the selected HTTP backend and its HTTP/2 dependency are available.                            |
| `_wire.py`, `_httpx.py`         | Merge request headers, decode requested content codings, format failures and share HTTPX's request loop. |
| `_retry.py`, `_retry_limits.py` | Set retryable statuses, budgets and backoff for the adapters.                                            |
| `_response.py`                  | Adapt native response metadata and buffered bodies.                                                      |

Import a backend from `nab_index.http.urllib3`, `nab_index.http.httpx` or `nab_index.http.httpx2`.
Install `nab-index[urllib3]` for urllib3, `nab-index[httpx]` for HTTPX or `nab-index[httpx2]` for
HTTPX2.

Each adapter returns the status, final URL after redirects and buffered body. The caller checks the
status and interprets the body. Use `IDENTITY_HEADERS` from `transport.py` for a download or range
request whose bytes must match the published artifact.
