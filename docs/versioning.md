# Versioning

PyreWire and wirelog version **independently**. PyreWire's version
number tracks PyreWire's own release cadence; the wirelog releases
it can run against are declared separately.

## How compatibility is declared

Each PyreWire build declares the oldest wirelog version it supports in
`MINIMUM_WIRELOG_VERSION` inside `src/pyrewire/_ffi/_loader.py`. The
loader rejects any libwirelog whose reported version is older than that
floor with `WirelogVersionError`.

- The minimum and newer releases are accepted, including main-branch
  snapshots such as `0.44.99`.
- Older releases are rejected because they may lack parser behavior or
  public symbols PyreWire now relies on.

## Why

wirelog's ABI is not yet stable. PyreWire validates CI and wheels
against an exact wirelog source ref, while the loader keeps the lower
bound explicit so developers can run newer main builds locally:

- `WIRELOG_VERSION` in CI pins the exact wirelog ref CI builds and tests
  against.
- `MINIMUM_WIRELOG_VERSION` in the loader rejects too-old builds at
  import time.
- Source distributions do not ship a wirelog binary; source installs use
  the same loader check against the libwirelog found at runtime.
- Wheels bundle a `libwirelog` built from the validated ref via
  `auditwheel` / `delocate` / `delvewheel`.

## PyreWire-only changes

A PyreWire-only fix (Python-side bug that does not need a new
wirelog) is a plain PyreWire patch bump; the supported wirelog floor is
unaffected.

## Moving to a new wirelog series

When PyreWire is rebuilt and re-validated against a new wirelog ref:

1. Update `WIRELOG_VERSION` in CI / `pyproject.toml` cibuildwheel
   sections to the new tag, branch, or commit SHA.
2. Update `MINIMUM_WIRELOG_VERSION` in `_loader.py` only if the new
   PyreWire code stops supporting older wirelog builds.
3. Record the change in the CHANGELOG.

PyreWire's own `__version__` is bumped only when there is a PyreWire
release to publish; it is **not** tied to the wirelog change.

## Current development pin

The current development branch builds and validates against wirelog
`v0.74.0` at peeled SHA `2baaa42ac0fbfb815682b3fb607aee1624d2978c`.
The minimum compatible runtime wirelog version is `0.74.0`.

## Compatibility table

| PyreWire        | Minimum wirelog | Validated wirelog ref                      | Notes                   |
| --------------- | --------------- | ------------------------------------------ | ----------------------- |
| `1.0.0`         | `0.44.0`        | `272edf3a24b25676f12c4b843d55510f5048dd2f` | Validated against wirelog `v0.50.0` (peeled tag SHA); runtime minimum remains `0.44.0`. |
| `1.0.1`         | `0.44.0`        | `0c6e0cdaee7db069be5d8d896bb59bdcb15673e9` | Validated against wirelog `v0.51.0` (peeled tag SHA); runtime minimum remains `0.44.0`. Bundled engine bumped to pick up the wirelog#914 single-body-rule derivation fix (#165). |
| `1.0.2`         | `0.44.0`        | `0c6e0cdaee7db069be5d8d896bb59bdcb15673e9` | Validated against wirelog `v0.51.0` (peeled tag SHA); runtime minimum remains `0.44.0`. PyreWire-only maintenance release (CI action bumps, SPDX headers, docs); no engine change. |
| `1.0.3`         | `0.52.0`        | `da82a14a7e1472e33aa6ed753b3bc3dfe28a68ba` | Validated against wirelog `v0.52.0` (peeled tag SHA); runtime minimum raised to `0.52.0`. Bundled engine bumped to v0.52.0 and the loader floor moved up to match. |
| `1.0.4`         | `0.52.0`        | `668f82ad69c2bbfc8e8111839302adf1360f55da` | Validated against wirelog `v0.53.0` (peeled tag SHA); runtime minimum remains `0.52.0`. Bundled engine bumped to v0.53.0 with no public C header or SONAME change. |
| `1.0.5`         | `0.52.0`        | `9f80877c82564cb92ea45bd6fffc2d681b0e13de` | Validated against wirelog `v0.54.0` (peeled tag SHA); runtime minimum remains `0.52.0`. Bundled engine bumped to v0.54.0 to pick up the wirelog#955 semijoin layout fix (#180); the public C header change is additive and the SONAME is unchanged. |
| `1.0.6`         | `0.52.0`        | `300f3e5150095c85331b561f1f42d99c27b4746f` | Validated against wirelog `v0.60.0` (peeled tag SHA); runtime minimum remains `0.52.0`. Bundled engine bumped to v0.60.0; the exported ABI is additive (19 new symbols, none removed) and the SONAME is unchanged. wirelog#1021 refuses a recursive `min()`/`max()` that shares an SCC with another relation - an engine-level compatibility break that reaches any program PyreWire runs. |
| `1.1.1`         | `0.52.0`        | `39a57cf3c4cdf02f97df0e951fe8ecea7a831e2c` | Validated against wirelog `v0.62.0` (peeled tag SHA); runtime minimum remains `0.52.0`. Typed Session methods require `0.60.0` or newer. Includes the arithmetic precedence change from wirelog `0.61.0`; expressions may produce different results (see changelog). |
| `1.1.2`         | `0.52.0`        | `c353350232c35356b34085abf5780a2fcb81e80f` | Validated against wirelog `v0.70.0` (peeled tag SHA); runtime minimum remains `0.52.0`. Bundled-engine refresh; the PyreWire public API is unchanged. |
| `1.1.3`         | `0.52.0`        | `c353350232c35356b34085abf5780a2fcb81e80f` | Adds CPython 3.15 wheels and CI coverage. Bundled wirelog remains `v0.70.0`; the runtime minimum and public API are unchanged. |
| `1.1.4`         | `0.52.0`        | `a782f54cdc13fa36dafb98ec4c80901cf240d3fe` | Validated against wirelog `v0.72.0` (peeled tag SHA); runtime minimum remains `0.52.0`. Bundled-engine refresh; the PyreWire public API is unchanged. |
| `1.2.0`         | `0.74.0`        | `2baaa42ac0fbfb815682b3fb607aee1624d2978c` | Validated against wirelog `v0.74.0` (peeled tag SHA); runtime minimum raised from `0.52.0` to `0.74.0`. Adds source inspection, reverse symbol lookup, and `MemoryBudgetError` / `IterationLimitError`, and changes several error and result behaviours (see changelog). |

The table grows with every release; the source of truth is the
[CHANGELOG](https://github.com/semantic-reasoning/PyreWire/blob/main/CHANGELOG.md).
