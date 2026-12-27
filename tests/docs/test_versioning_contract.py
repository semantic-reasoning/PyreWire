# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Regression coverage for the documented PyreWire/wirelog compatibility contract."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

# The wirelog ref the current development branch bundles and validates against.
PINNED_WIRELOG_SHA = "2baaa42ac0fbfb815682b3fb607aee1624d2978c"
# Historical pins kept frozen in the compatibility table, one per release.
WIRELOG_SHA_100 = "272edf3a24b25676f12c4b843d55510f5048dd2f"
WIRELOG_SHA_101 = "0c6e0cdaee7db069be5d8d896bb59bdcb15673e9"
WIRELOG_SHA_102 = WIRELOG_SHA_101
WIRELOG_SHA_103 = "da82a14a7e1472e33aa6ed753b3bc3dfe28a68ba"
WIRELOG_SHA_104 = "668f82ad69c2bbfc8e8111839302adf1360f55da"
WIRELOG_SHA_105 = "9f80877c82564cb92ea45bd6fffc2d681b0e13de"
WIRELOG_SHA_106 = "300f3e5150095c85331b561f1f42d99c27b4746f"
WIRELOG_SHA_112 = "c353350232c35356b34085abf5780a2fcb81e80f"
WIRELOG_SHA_114 = "a782f54cdc13fa36dafb98ec4c80901cf240d3fe"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _read(path: str) -> str:
    return (_repo_root() / path).read_text(encoding="utf-8")


def _versioning_row(version: str) -> list[str]:
    pattern = re.compile(rf"^\|\s*`{re.escape(version)}`\s*\|(.+)\|$", re.MULTILINE)
    match = pattern.search(_read("docs/versioning.md"))
    assert match is not None, f"docs/versioning.md missing PyreWire {version} row"
    return [cell.strip() for cell in match.group(1).split("|")]


def test_versioning_documents_100_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.0.0")

    assert minimum == "`0.44.0`"
    assert validated_ref == f"`{WIRELOG_SHA_100}`"
    assert "v0.50.0" in notes
    assert "runtime minimum remains `0.44.0`" in notes
    assert "peeled tag SHA" in notes


def test_versioning_documents_101_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.0.1")

    assert minimum == "`0.44.0`"
    assert validated_ref == f"`{WIRELOG_SHA_101}`"
    assert "v0.51.0" in notes
    assert "runtime minimum remains `0.44.0`" in notes
    assert "peeled tag SHA" in notes


def test_versioning_documents_103_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.0.3")

    assert minimum == "`0.52.0`"
    assert validated_ref == f"`{WIRELOG_SHA_103}`"
    assert "v0.52.0" in notes
    assert "runtime minimum raised to `0.52.0`" in notes
    assert "peeled tag SHA" in notes


def test_versioning_documents_104_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.0.4")

    assert minimum == "`0.52.0`"
    assert validated_ref == f"`{WIRELOG_SHA_104}`"
    assert "v0.53.0" in notes
    assert "runtime minimum remains `0.52.0`" in notes
    assert "peeled tag SHA" in notes


def test_versioning_documents_105_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.0.5")

    assert minimum == "`0.52.0`"
    assert validated_ref == f"`{WIRELOG_SHA_105}`"
    assert "v0.54.0" in notes
    assert "runtime minimum remains `0.52.0`" in notes
    assert "peeled tag SHA" in notes


def test_versioning_documents_106_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.0.6")

    assert minimum == "`0.52.0`"
    assert validated_ref == f"`{WIRELOG_SHA_106}`"
    assert "v0.60.0" in notes
    assert "runtime minimum remains `0.52.0`" in notes
    assert "peeled tag SHA" in notes


def test_versioning_documents_111_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.1.1")

    assert minimum == "`0.52.0`"
    assert validated_ref == "`39a57cf3c4cdf02f97df0e951fe8ecea7a831e2c`"
    assert "v0.62.0" in notes
    assert "runtime minimum remains `0.52.0`" in notes
    assert "Typed Session methods require `0.60.0` or newer" in notes
    assert "arithmetic precedence" in notes


def test_versioning_documents_112_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.1.2")

    assert minimum == "`0.52.0`"
    assert validated_ref == f"`{WIRELOG_SHA_112}`"
    assert "v0.70.0" in notes
    assert "runtime minimum remains `0.52.0`" in notes
    assert "PyreWire public API is unchanged" in notes


def test_versioning_documents_114_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.1.4")

    assert minimum == "`0.52.0`"
    assert validated_ref == f"`{WIRELOG_SHA_114}`"
    assert "v0.72.0" in notes
    assert "runtime minimum remains `0.52.0`" in notes
    assert "PyreWire public API is unchanged" in notes


def test_versioning_documents_120_wirelog_pin_and_runtime_floor():
    minimum, validated_ref, notes = _versioning_row("1.2.0")

    assert minimum == "`0.74.0`"
    assert validated_ref == f"`{PINNED_WIRELOG_SHA}`"
    assert "v0.74.0" in notes
    assert "raised from `0.52.0` to `0.74.0`" in notes


def test_versioning_documents_current_development_wirelog_pin():
    text = _read("docs/versioning.md")

    assert "current development branch" in text
    assert "v0.74.0" in text
    assert PINNED_WIRELOG_SHA in text
    assert "minimum compatible runtime wirelog version is `0.74.0`" in text


def test_versioning_explains_sdist_and_wheel_wirelog_behavior():
    text = _read("docs/versioning.md")

    assert "Source distributions" in text
    assert "do not ship a wirelog binary" in text
    assert "source installs" in text
    assert "loader check" in text
    assert "Wheels bundle" in text
    assert "validated ref" in text


def test_wirelog_pins_and_loader_floor_match_current_contract():
    pyproject = tomllib.loads(_read("pyproject.toml"))
    ci = yaml.safe_load(_read(".github/workflows/ci.yml"))
    loader = _read("src/pyrewire/_ffi/_loader.py")

    ci_wirelog_version = ci["jobs"]["test"]["env"]["WIRELOG_VERSION"]
    assert "vars.WIRELOG_VERSION" in ci_wirelog_version
    assert PINNED_WIRELOG_SHA in ci_wirelog_version
    assert "68eb9c" not in ci_wirelog_version

    cibw = pyproject["tool"]["cibuildwheel"]
    assert cibw["environment"]["WIRELOG_VERSION"] == PINNED_WIRELOG_SHA
    assert cibw["linux"]["environment"]["WIRELOG_VERSION"] == PINNED_WIRELOG_SHA
    assert cibw["macos"]["environment"]["WIRELOG_VERSION"] == PINNED_WIRELOG_SHA
    assert cibw["windows"]["environment"]["WIRELOG_VERSION"] == PINNED_WIRELOG_SHA

    assert re.search(
        r"^MINIMUM_WIRELOG_VERSION:\s*tuple\[int, int, int\]\s*=\s*\(0,\s*74,\s*0\)",
        loader,
        re.MULTILINE,
    )
