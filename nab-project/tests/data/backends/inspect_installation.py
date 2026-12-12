"""Read installed packages and fixture attributes from a build interpreter."""

import json
import sys
from importlib import import_module
from importlib.metadata import distributions, version
from importlib.resources import files


def inspect_installation(args: list[str]) -> str | list[tuple[str, str]]:
    """Return the requested observation from inside the build environment."""
    match args:
        case ["version", package]:
            import_module(package)
            return version(package)
        case ["attribute", package, attribute]:
            value = vars(import_module(package))[attribute]
            if isinstance(value, str):
                return value
            message = f"{package}.{attribute} must be a string"
            raise TypeError(message)
        case ["data", package, filename]:
            return files(package).joinpath(filename).read_text(encoding="utf-8")
        case ["distributions"]:
            return sorted(
                (dist.metadata["Name"], dist.version) for dist in distributions()
            )
        case _:
            message = f"unknown installation check {args}"
            raise ValueError(message)


if __name__ == "__main__":
    sys.stdout.write(json.dumps(inspect_installation(sys.argv[1:])) + "\n")
