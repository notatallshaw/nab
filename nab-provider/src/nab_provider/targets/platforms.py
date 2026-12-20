"""Platform IDs, wheel architectures and marker values for declared targets."""

from __future__ import annotations

# Linux uses the same architecture name in platform IDs, markers and wheels.
_LINUX_ARCHITECTURES = (
    "x86_64",
    "aarch64",
    "i686",
    "armv7l",
    "ppc64",
    "ppc64le",
    "s390x",
    "riscv64",
    "loongarch64",
)

PLATFORM_ARCH: dict[str, str] = {
    **{f"linux_{arch}": arch for arch in _LINUX_ARCHITECTURES},
    "android_arm64_v8a": "arm64_v8a",
    "android_x86_64": "x86_64",
    "macos_arm64": "arm64",
    "macos_x86_64": "x86_64",
    "windows_x86": "x86",
    "windows_x86_on_amd64": "x86",
    "windows_amd64": "amd64",
    "windows_arm64": "arm64",
}

PLATFORM_KIND = {name: name.partition("_")[0] for name in PLATFORM_ARCH}


# The OS/arch PEP 508 marker values per matrix platform id.  These are
# the most common values for the named machine; they drive marker
# evaluation only, never the resolver's own constraints.
PLATFORM_MARKERS: dict[str, dict[str, str]] = {
    **{
        f"linux_{arch}": {
            "sys_platform": "linux",
            "platform_system": "Linux",
            "platform_machine": arch,
            "os_name": "posix",
        }
        for arch in _LINUX_ARCHITECTURES
    },
    # Android wheel tags use the NDK ABI. Markers use the machine name.
    "android_arm64_v8a": {
        "sys_platform": "android",
        "platform_system": "Android",
        "platform_machine": "aarch64",
        "os_name": "posix",
    },
    "android_x86_64": {
        "sys_platform": "android",
        "platform_system": "Android",
        "platform_machine": "x86_64",
        "os_name": "posix",
    },
    "macos_arm64": {
        "sys_platform": "darwin",
        "platform_system": "Darwin",
        "platform_machine": "arm64",
        "os_name": "posix",
    },
    "macos_x86_64": {
        "sys_platform": "darwin",
        "platform_system": "Darwin",
        "platform_machine": "x86_64",
        "os_name": "posix",
    },
    # On 64-bit Windows a 32-bit interpreter can report the host machine
    # through PROCESSOR_ARCHITEW6432 while it still loads win32 wheels.
    **{
        name: {
            "sys_platform": "win32",
            "platform_system": "Windows",
            "platform_machine": machine,
            "os_name": "nt",
        }
        for name, machine in (
            ("windows_x86", "x86"),
            ("windows_x86_on_amd64", "AMD64"),
            ("windows_amd64", "AMD64"),
            ("windows_arm64", "ARM64"),
        )
    },
}
