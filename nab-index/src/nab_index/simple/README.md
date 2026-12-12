# Simple API

This package reads project pages and routes artifact requests to the selected index.

| Module       | Responsibility                                                                     |
| ------------ | ---------------------------------------------------------------------------------- |
| `client.py`  | Fetch remote listings, sidecars, and raw artifacts.                                |
| `cached.py`  | Revalidate remote pages and reuse listings and metadata through `nab_index.cache`. |
| `local.py`   | Read `file://` project pages and flat wheelhouses.                                 |
| `routing.py` | Apply explicit index pins or choose the first index with files for the project.    |
| `listing.py` | Return files and the availability report together from each lookup.                |

The response reader validates the served format and converts HTML project pages to the same JSON
shape used by the remote parser and raw cache. The local reader uses the same HTML tokenizer and
filename rules, and resolves local links against the page's filesystem URL. Distribution records and
index settings live in `nab_index.simple.files` and `nab_index.simple.config`.
