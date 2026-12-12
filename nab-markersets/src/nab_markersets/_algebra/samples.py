"""Representative strings and versions for marker domain partitions."""

from __future__ import annotations

from packaging.version import InvalidVersion, Version


def substring_cost(text: str) -> int:
    """Return the iteration count of the quadratic substring loop over ``text``."""
    n = len(text)
    return n * (n + 1) // 2


def substrings(text: str) -> list[str]:
    """Return every distinct substring, including the empty string."""
    out = {""}
    n = len(text)
    for i in range(n):
        for j in range(i + 1, n + 1):
            out.add(text[i:j])
    return sorted(out)


def version_neighbors(text: str) -> list[str]:
    """Sample adjacent versions and equivalent forms of a literal."""
    base = text.removesuffix(".*")
    try:
        version = Version(base)
    except InvalidVersion:
        return []

    release = version.release
    epoch = version.epoch
    major = release[0]
    release_str = ".".join(str(part) for part in release)
    pre_part = f"{version.pre[0]}{version.pre[1]}" if version.pre is not None else ""
    out = [base, *_equal_twins(version)]

    # Bumps stay in the literal's epoch: 1!3.9 bumps to 1!3.10, not 3.10, which sorts
    # below and leaves the band above the literal unrepresented.
    prefix = f"{epoch}!" if epoch else ""
    bumps = [prefix + ".".join(str(x) for x in (*release[:-1], release[-1] + 1))]
    if len(release) > 1:
        bumps.append(f"{prefix}{major}.{release[1] + 1}")
    bumps.append(f"{prefix}{major + 1}")
    if epoch:
        # The band above a non-zero-epoch literal runs into the next epoch,
        # beyond any same-epoch bump.
        bumps.append(f"{epoch + 1}!0")

    for bump in bumps:
        out.append(bump)
        out.append(f"{bump}.dev0")

    out.extend(_suffix_neighbors(version, release_str, pre_part))

    # A suffix after a local label stays local; public neighbours need their own stem.
    stems = (base, version.public) if version.local is not None else (base,)
    for stem in stems:
        for suffix in (".dev0", "a0", ".post0", ".1", "+l"):
            candidate = f"{stem}{suffix}"
            if is_version(candidate):
                out.append(candidate)
    return out


def _suffix_neighbors(version: Version, release_str: str, pre_part: str) -> list[str]:
    """Mint the points adjacent to a pre/post/dev literal.

    An exclusive comparison excludes the literal's own lower-precedence
    variants, so the adjacent point is the next or previous suffix of the same
    release, which no release bump reaches.
    """
    out: list[str] = []
    epoch = version.epoch
    if version.pre is not None:
        letter, number = version.pre
        out.append(str(Version(f"{epoch}!{release_str}{letter}{number + 1}")))

    if version.post is not None:
        out.append(
            str(Version(f"{epoch}!{release_str}{pre_part}.post{version.post + 1}"))
        )

    if version.dev is not None:
        post_part = f".post{version.post}" if version.post is not None else ""
        stem = f"{epoch}!{release_str}{pre_part}{post_part}"
        out.append(str(Version(f"{stem}.dev{version.dev + 1}")))
        if version.dev > 0:
            out.append(str(Version(f"{stem}.dev{version.dev - 1}")))
    return out


def _equal_twins(version: Version) -> list[str]:
    """Mint the points separating the literal's version reading from its string one.

    ``in``/``not in`` and an invalid specifier fall through to a raw string
    test, so separating that reading from PEP 440 matching needs the release
    zero-padded. A local-tagged literal also needs the local-stripped release,
    since a specifier built from a public point ignores a local label.
    """
    padded = version.__replace__(release=(*version.release, 0))
    if version.local is None:
        return [str(padded)]
    return [version.public, str(padded)]


def is_version(text: str) -> bool:
    """Whether ``text`` is a realisable version value (no ``.*`` pattern)."""
    try:
        Version(text)
    except InvalidVersion:
        return False
    return True
