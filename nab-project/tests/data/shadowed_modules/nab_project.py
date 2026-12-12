"""Fail if a preparation worker imports nab-project from the caller's directory."""

message = "preparation worker imported nab_project from the caller's directory"
raise RuntimeError(message)
