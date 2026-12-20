# Platform tags

```toml
[tool.nab.matrix]
python = "==3.15"
platforms = [
    "windows_amd64",
    { id = "linux_x86_64", libc = "musl", runs-on-libc = "1.2" },
    { id = "macos_arm64", runs-on-macos = "14.0" },
]
```

A bare platform id uses its defaults. A table adds wheel compatibility settings; each table requires
`id`. See the
[tag specification](https://packaging.python.org/en/latest/specifications/platform-compatibility-tags/)
for filename formats.

## Supported platforms

| System  | IDs                                                                                                                                                |
| ------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| Android | `android_arm64_v8a`, `android_x86_64`                                                                                                              |
| Linux   | `linux_x86_64`, `linux_aarch64`, `linux_i686`, `linux_armv7l`, `linux_ppc64`, `linux_ppc64le`, `linux_s390x`, `linux_riscv64`, `linux_loongarch64` |
| macOS   | `macos_arm64`, `macos_x86_64`                                                                                                                      |
| Windows | `windows_amd64`, `windows_arm64`, `windows_x86`, `windows_x86_on_amd64`                                                                            |

## Android

For CPython 3.13 and later, use the
[Android wheel ABI](https://packaging.python.org/en/latest/specifications/platform-compatibility-tags/#android)
and set the API level of the oldest device you support.

```toml
[tool.nab.matrix]
python = "==3.13"
platforms = [
    { id = "android_arm64_v8a", android-api-level = 24 },
    { id = "android_x86_64", android-api-level = 24 },
]
```

The Arm64 target uses `aarch64` for `platform_machine` and `arm64_v8a` for wheel filenames. Both
targets set `sys_platform` to `android` and `platform_system` to `Android`. Linux wheels are
ineligible even on a matching CPU.

Nab accepts API levels from 16 through 99. At level 24 a wheel tagged `android_24_arm64_v8a` can
install on the Arm64 target, while `android_25_arm64_v8a` requires a newer device. Omitting the
level leaves the choice to the installer. The API level is separate from the Android release string
used by `platform_release`.

## 32-bit Python on Windows

Both 32-bit targets accept `win32` wheels. Choose the target using
[`platform.machine()`](https://docs.python.org/3/library/platform.html#platform.machine) on the
interpreter that will install the lock. Use `windows_x86` for `x86` and `windows_x86_on_amd64` for
`AMD64`.

A 32-bit and a 64-bit interpreter can both report `AMD64`. When their other markers also agree, they
must share package versions in a combined lock. Each interpreter selects its own wheel at
installation.

## Linux libc

Within `[tool.nab.matrix]`:

```toml
platforms = [{ id = "linux_x86_64", libc = "glibc", runs-on-libc = "2.28" }]
```

This accepts `manylinux_2_17` and `manylinux_2_28` wheels and rejects `manylinux_2_34`. Use
`libc = "musl"` for musllinux wheels. One target accepts one libc family; glibc is the default.

With no `runs-on-libc`, Nab retains every libc level and leaves compatibility to installation. The
configured major must be glibc `2` or musl `1`. Raising the floor admits newer wheels without
excluding older compatible wheels. These settings apply only to Linux.

## macOS version

Within `[tool.nab.matrix]`:

```toml
platforms = [{ id = "macos_arm64", runs-on-macos = "14.0" }]
```

Wheels requiring macOS 15 are excluded. With no floor, all macOS levels remain eligible. The minimum
is 10.4 on x86-64 or 11.0 on Apple Silicon. `runs-on-macos` applies only to macOS.

## PyPy ABI

```toml
[tool.nab.matrix]
python = ">=3.10,<3.13"
platforms = ["windows_amd64", "macos_arm64"]

# Add PyPy with a specific native ABI.
[[tool.nab.matrix.include]]
python = "==3.11"
implementations = ["pypy"]
platforms = [
    { id = "windows_amd64", pypy-abi = "pp80" },
    { id = "macos_arm64", pypy-abi = "pp80" },
]
```

`pp80` accepts `pypy311_pp80` native wheels and excludes `pypy311_pp73`; pure Python wheels remain
eligible. Without `pypy-abi`, Nab retains all native ABIs for that Python minor. A host resolve uses
the running interpreter's ABI.

The setting also works in `environment.platform` or after a CLI platform ID as `pypy-abi=pp80`.
Every target using it must be PyPy. To cover two PyPy ABIs on the same platform, add the second
target with `[[tool.nab.matrix.include]]`. Both targets must agree on package selections and pins
because PEP 508 markers cannot distinguish their ABIs.

## GraalPy ABI

To lock for GraalPy running Python 3.13 on Linux, set the implementation and optionally pin the
application binary interface (ABI) used by native extensions.

```toml
[tool.nab.matrix]
python = "==3.13"
implementations = ["graalpy"]
platforms = [{ id = "linux_x86_64", graalpy-abi = "graalpy253" }]
```

On the target interpreter, run
`python -c "from packaging.tags import sys_tags; print(next(sys_tags()))"` with
[packaging](https://packaging.pypa.io/en/stable/tags.html#packaging.tags.sys_tags) installed. For
`graalpy313-graalpy253_313_native-linux_x86_64`, use the ABI prefix `graalpy253`. GraalPy 25.6.5
reports this prefix on Linux, so check the tag before choosing a value.

Without `graalpy-abi`, nab retains native wheels from all GraalPy ABI families for the selected
Python minor. Set the prefix to require a specific family. Compatible pure Python wheels remain
eligible. In a mixed matrix, put this setting in the GraalPy platform override or a separate
[include entry](target-matrix.md). A host resolve uses the running interpreter's own tags.

## Free-threaded CPython

For one declared target:

```toml
[tool.nab.environment]
python = "3.15"
platform = { id = "linux_x86_64", free-threaded = true }
```

`free-threaded = true` requires CPython 3.13 or newer and defaults to `false`. It selects the
`cp3XXt` ABI and accepts compatible `abi3t` wheels. CPython 3.15 introduced the free-threaded stable
ABI in [PEP 803](https://peps.python.org/pep-0803/).

Runtime GIL settings do not change the ABI. For both builds in one matrix, set
[matrix.free-threaded = [false, true]](target-matrix.md#select-python-builds).

## Kernel marker values

```toml
[tool.nab.matrix]
python = "==3.15"
platforms = [
    { id = "linux_x86_64", platform-release = "5.15.0", platform-version = "custom" },
]
```

`platform-release` and `platform-version` set PEP 508 markers without changing wheel tags. Both
default to `""`. With those defaults, `platform_release >= "5.10"` excludes a dependency, while
`platform_version == ""` includes it.

## Multiple variants and builds

For glibc and musl targets sharing a lock:

```toml
[tool.nab.matrix]
python = "==3.15"
platforms = [{ id = "linux_x86_64", libc = "glibc", runs-on-libc = "2.28" }]

# Add musl without repeating an ID within one platform list.
[[tool.nab.matrix.include]]
platforms = [{ id = "linux_x86_64", libc = "musl", runs-on-libc = "1.2" }]
```

Each entry may name a platform id once. PEP 508 cannot distinguish libc families or threading
variants, so targets sharing a marker environment must agree on package selections and pins. Nab
rejects incompatible selections.

Declared platform targets default to `build-policy = "never"`. Host metadata builds require both an
`assume-universal-deps` assertion and an explicit [build policy](build-policy.md).
