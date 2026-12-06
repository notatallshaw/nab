# HTTP transport

This package sends requests and returns buffered responses. Index listing, artifact and cache policy
live in the parent package.

| Module                          | Responsibility                                                                                           |
| ------------------------------- | -------------------------------------------------------------------------------------------------------- |
| `transport.py`                  | Define the response and async transport contracts used by index, project and CLI code.                   |
| `urllib3.py`                    | Run blocking requests in worker threads and own a connection pool per thread.                            |
| `httpx.py`, `httpx2.py`         | Own the optional async clients. HTTPX2 creates its client on the first request.                          |
| `_wire.py`, `_httpx.py`         | Merge request headers, decode requested content codings, format failures and share HTTPX's request loop. |
| `_retry.py`, `_retry_limits.py` | Set retryable statuses, budgets and backoff for the adapters.                                            |
| `_response.py`                  | Adapt native response metadata and buffered bodies.                                                      |

Import a backend from `nab_index.http.urllib3`, `nab_index.http.httpx` or `nab_index.http.httpx2`.
HTTPX and HTTPX2 each need their matching `nab-index` extra. The older
`nab_index.urllib3_async_transport` import still resolves to `Urllib3AsyncTransport`.

Each adapter returns the status and final URL after redirects. The caller decides whether the status
supplies the content it asked for. Use `IDENTITY_HEADERS` from `transport.py` for a download or
range request whose bytes must match the published artifact.
