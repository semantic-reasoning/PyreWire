# Support Matrix

This page documents the supported PyreWire v1 installation targets.
It is a release contract, not a list of every platform that might work
from source.

## Python

PyreWire v1 supports CPython 3.11, 3.12, 3.13, 3.14, and 3.15.

## Wheels

Published wheels bundle `libwirelog`; users installing those wheels do
not need to install wirelog separately.

| Platform | Wheel target | Build and test runner | Notes |
| -------- | ------------ | --------------------- | ----- |
| Linux | `manylinux_2_28` `x86_64` | `ubuntu-24.04` | Built with cibuildwheel's manylinux container and repaired with auditwheel. |
| macOS | `arm64` | `xcode-27` | Apple Silicon only, macOS 11.0 or newer; no macOS Intel or universal2 wheel is produced. |
| Windows | `win_amd64` / `AMD64` | `windows-2025` | Built with MSVC (Visual Studio 2026) and repaired with delvewheel. |

The bundled library is built from wirelog v0.73.0, using peeled SHA
`ab4ca8f5c7110acd897b60bc9da16ea6faf911d3`.

## Source Distributions

Source distributions do not bundle `libwirelog`. A source install needs
a compatible system `libwirelog` that PyreWire can discover at runtime.
The minimum compatible wirelog version is >= 0.73.0.

PyreWire searches for `libwirelog` through its normal loader order,
including the system dynamic linker and `pkg-config`. Set `WIRELOG_LIB`
to the explicit path of a compatible library when automatic discovery is
not enough.
