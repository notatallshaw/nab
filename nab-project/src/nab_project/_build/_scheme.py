"""Write the active interpreter's install scheme for the build environment."""

if __name__ == "__main__":
    import json
    import sys
    import sysconfig

    scheme = {
        "paths": sysconfig.get_paths(),
        "prefix": sys.prefix,
        "py_version": f"{sys.version_info.major}.{sys.version_info.minor}",
    }
    sys.stdout.write(json.dumps(scheme))  # noqa: TID251 - payload for the parent process
