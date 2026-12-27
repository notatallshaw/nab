"""Compare declared target tags, compressed tag parsing and wheel selection with packaging."""

from __future__ import annotations

from typing import Annotated, Literal

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from packaging.tags import Tag, compatible_tags, cpython_tags
from packaging.utils import BuildTag, parse_wheel_filename

from nab_candidates.records import replace_record
from nab_provider.index.files import WheelFile
from nab_provider.targets.platforms import PLATFORM_ARCH, PLATFORM_KIND
from nab_provider.targets.tags import (
    _MACOS_TAG_FLOOR,
    PlatformSpec,
    TagSet,
    _platform_tags_for_spec,
)
from nab_provider.testing import make_wheel

from .settings import PROPERTY_SETTINGS

pytestmark = pytest.mark.property

# Hypothesis draws each argument from its annotation, including the strategies
# for combinations such as a platform with its supported version fields.
PythonVersion = Literal["3.8", "3.9", "3.10", "3.11", "3.12", "3.13", "3.14", "3.15"]
Implementation = Literal["cpython", "pypy", "graalpy"]


@st.composite
def declared_platforms(draw: st.DrawFn) -> PlatformSpec:
    """Generate a target using only the settings its platform accepts."""
    platform = draw(st.sampled_from(tuple(PLATFORM_KIND)))
    kind = PLATFORM_KIND[platform]
    threaded = draw(st.booleans())

    if kind == "linux":
        if draw(st.booleans()):
            return PlatformSpec(
                platform,
                libc="musl",
                runs_on_libc=(1, draw(st.integers(0, 4))),
                free_threaded=threaded,
            )

        return PlatformSpec(
            platform,
            runs_on_libc=(2, draw(st.integers(0, 35))),
            free_threaded=threaded,
        )

    if kind == "macos":
        floor = _MACOS_TAG_FLOOR[PLATFORM_ARCH[platform]]
        versions = st.tuples(st.integers(10, 15), st.integers(0, 15))
        deployment = draw(st.none() | versions.filter(lambda version: version >= floor))
        return PlatformSpec(platform, runs_on_macos=deployment, free_threaded=threaded)

    if kind == "android":
        level = draw(st.sampled_from((None, 16, 21, 35)))
        return PlatformSpec(platform, android_api_level=level, free_threaded=threaded)

    return PlatformSpec(platform, free_threaded=threaded)


DeclaredPlatform = Annotated[PlatformSpec, declared_platforms()]


def _tag_orders(
    python_version: PythonVersion, spec: PlatformSpec, implementation: Implementation
) -> tuple[TagSet, tuple[Tag, ...]]:
    """Build nab's compact tag order and an independent full expansion."""
    major, minor = map(int, python_version.split("."))
    platforms = _platform_tags_for_spec(spec)

    if implementation == "cpython":
        interpreter = f"cp{major}{minor}"
        abi = interpreter + ("t" if spec.free_threaded else "")
        native = cpython_tags((major, minor), abis=[abi], platforms=platforms)
        portable_interpreter = interpreter
    else:
        # PyPy also advertises pp3-none-any. GraalPy has no corresponding tag.
        if implementation == "pypy":
            spec = replace_record(spec, pypy_abi="pp73")
            interpreter = f"pp{major}{minor}"
            abi = f"pypy{major}{minor}_pp73"
            portable_interpreter = f"pp{major}"
        else:
            spec = replace_record(spec, graalpy_abi="graalpy253")
            interpreter = f"graalpy{major}{minor}"
            abi = f"graalpy253_{major}{minor}_native"
            portable_interpreter = None

        native = (
            Tag(interpreter, family, platform)
            for family in (abi, "none")
            for platform in platforms
        )

    target = TagSet.for_spec(
        python_version=python_version, spec=spec, implementation=implementation
    )
    portable = compatible_tags((major, minor), portable_interpreter, platforms)
    return target, (*native, *portable)


@given(...)
@PROPERTY_SETTINGS
def test_tag_order_matches_packaging(
    python_version: PythonVersion,
    spec: DeclaredPlatform,
    implementation: Implementation,
) -> None:
    target, expected = _tag_orders(python_version, spec, implementation)

    assert target.ordered == expected


WHEEL_PLATFORMS = (
    "any",
    "manylinux_2_17_x86_64",
    "manylinux2014_x86_64",
    "manylinux_2_28_x86_64",
    "manylinux1_x86_64",
    "musllinux_1_2_x86_64",
    "linux_x86_64",
    "macosx_11_0_arm64",
    "macosx_10_13_x86_64",
    "macosx_10_9_universal2",
    "win_amd64",
    "android_21_x86_64",
    "manylinux_2_17_aarch64",
)
WHEEL_INTERPRETERS = (
    "py3",
    "py2.py3",
    "cp38",
    "cp39",
    "cp310",
    "cp311",
    "cp312",
    "cp313",
    "cp315",
    "pp310",
    "graalpy313",
)
WHEEL_ABIS = (
    "none",
    "abi3",
    "abi3t",
    "cp310",
    "cp311",
    "cp312",
    "cp313",
    "cp315t",
    "pypy310_pp73",
    "graalpy253_313_native",
)


@st.composite
def wheel_files(draw: st.DrawFn) -> WheelFile:
    """Mix compatible, compressed and foreign wheel tags."""
    interpreter = draw(st.sampled_from(WHEEL_INTERPRETERS))
    abi = draw(st.sampled_from(WHEEL_ABIS))
    platform = draw(st.sampled_from(WHEEL_PLATFORMS))
    return make_wheel(tag=f"{interpreter}-{abi}-{platform}")


WheelChoices = Annotated[list[WheelFile], st.lists(wheel_files(), max_size=8)]


@given(...)
@example(
    wheels=[make_wheel(tag="py2.py3-none-any"), make_wheel()],
    python_version="3.15",
    spec=PlatformSpec("linux_x86_64"),
    implementation="cpython",
)
@PROPERTY_SETTINGS
def test_pick_uses_the_first_matching_tag(
    wheels: WheelChoices,
    python_version: PythonVersion,
    spec: DeclaredPlatform,
    implementation: Implementation,
) -> None:
    target, order = _tag_orders(python_version, spec, implementation)
    offered = [(wheel, parse_wheel_filename(wheel.filename)[3]) for wheel in wheels]

    # Walking the tags first keeps the earliest match, even if a tag repeats.
    expected = next(
        (wheel for tag in order for wheel, tags in offered if tag in tags), None
    )

    assert target.pick(wheels) is expected


BUILD_TAGS = (
    "0",
    "1",
    "5",
    "42",
    "999999999",
    "1000000000",
    "1753900000",
    "1753900001",
    "20260730123456",
    "3post1",
)


WheelBuilds = Annotated[
    list[str],
    st.lists(st.sampled_from(BUILD_TAGS), min_size=1, max_size=4, unique=True),
]


def _build_tag(wheel: WheelFile) -> BuildTag:
    return parse_wheel_filename(wheel.filename)[2]


@given(...)
@PROPERTY_SETTINGS
def test_pick_prefers_the_highest_build_tag(
    builds: WheelBuilds, *, untagged: bool, python_version: PythonVersion
) -> None:
    wheels = [
        WheelFile(
            filename=f"pkg-1.0-{build}-py3-none-any.whl",
            url=f"https://example.com/pkg-1.0-{build}-py3-none-any.whl",
            version="1.0",
            requires_python=None,
            has_metadata=True,
            upload_time=None,
        )
        for build in builds
    ]
    if untagged:
        wheels.append(make_wheel())

    target = TagSet.for_spec(
        python_version=python_version, spec=PlatformSpec("linux_x86_64")
    )

    assert target.pick(wheels) is max(wheels, key=_build_tag)


@given(...)
@PROPERTY_SETTINGS
def test_platform_tags_are_never_empty(spec: DeclaredPlatform) -> None:
    """Packaging would substitute the host platforms for an empty sequence."""
    assert _platform_tags_for_spec(spec)
