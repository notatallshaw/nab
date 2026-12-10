"""Fail if a build interpreter imports sysconfig from its inherited path."""

message = "build interpreter imported sysconfig from PYTHONPATH"
raise RuntimeError(message)
