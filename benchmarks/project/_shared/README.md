# Shared project benchmark code

`config.py` converts scenario settings into inputs for project resolution. `host.py` records
interpreter and platform details, and `source.py` identifies the checkout used for a run.

The result modules validate single-environment and universal reports. The JSON, date, and path
helpers keep shared values consistent across readers and writers.
