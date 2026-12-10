# Native lock formats

`uv.py`, `pdm.py`, and `poetry.py` each render the package and artifact records their installer
expects. `projection.py` uses the shared package rows and checks that a native lock can identify
each index release. `common.py` derives shared install contexts from the resolved markers.
`identity.py` calculates the project fingerprint for the chosen format. `saved.py` records selected
rows and local artifact hashes. It checks the saved document digests and decodes the selected rows
for `../check.py`.
