# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Regression coverage for the main CI workflow."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

yaml = pytest.importorskip("yaml")


def _workflow_text() -> str:
    path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml"
    assert path.is_file(), f"CI workflow missing: {path}"
    return path.read_text(encoding="utf-8")


def _workflow() -> dict[str, Any]:
    return yaml.safe_load(_workflow_text())


def test_ci_default_wirelog_version_is_exact_sha():
    env = _workflow()["jobs"]["test"]["env"]
    default = str(env["WIRELOG_VERSION"])
    assert "ab4ca8f5c7110acd897b60bc9da16ea6faf911d3" in default


def test_ci_matrix_drops_python_310():
    matrix = _workflow()["jobs"]["test"]["strategy"]["matrix"]
    pythons = matrix["python"]
    assert pythons == ["3.11", "3.12", "3.13", "3.14", "3.15"]


def test_ci_matrix_uses_current_hosted_runners():
    # PR CI tests on xcode-27 (macOS 27 with Xcode 27), which is also Apple
    # Silicon: jobs pinned to macos-15, and later macos-latest, were often
    # cancelled unassigned for lack of runners. The
    # wheel build and install test stay pinned to macos-15 (see
    # test_support_matrix.py), so the published wheels keep their target.
    # windows-latest is the same Windows Server 2025 / Visual Studio 2026
    # image as windows-2025-vs2026, whose label GitHub is deprecating.
    # ubuntu-26.04 is the current GA Ubuntu image; the Linux wheels are
    # still built on ubuntu-24.04 inside the manylinux_2_28 container.
    matrix = _workflow()["jobs"]["test"]["strategy"]["matrix"]
    assert matrix["os"] == ["ubuntu-26.04", "xcode-27", "windows-latest"]


def test_ci_lint_runs_on_the_test_ubuntu_image():
    jobs = _workflow()["jobs"]
    assert jobs["lint"]["runs-on"] == "ubuntu-26.04"


def test_ci_uses_node24_actions():
    text = _workflow_text()
    assert "actions/checkout@v4" not in text
    assert "actions/checkout@v5" not in text
    assert "actions/checkout@v6" not in text
    assert "actions/setup-python@v5" not in text
    assert "actions/cache@v4" not in text
    assert "ilammy/msvc-dev-cmd" not in text
    assert "actions/checkout@v7" in text
    assert "actions/setup-python@v7" in text
    assert "actions/cache@v6" in text


def test_all_workflows_use_node24_core_actions():
    workflow_dir = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    for path in workflow_dir.glob("*.yml"):
        text = path.read_text(encoding="utf-8")
        assert "actions/checkout@v4" not in text, path
        assert "actions/checkout@v5" not in text, path
        assert "actions/checkout@v6" not in text, path
        assert "actions/setup-python@v5" not in text, path
        assert "actions/cache@v4" not in text, path
        assert "actions/upload-artifact@v4" not in text, path
        assert "actions/download-artifact@v4" not in text, path
        assert "ilammy/msvc-dev-cmd" not in text, path


def test_ci_workflow_has_least_privilege_permissions():
    assert _workflow()["permissions"] == {"contents": "read"}


def test_ci_wirelog_sha_resolver_accepts_exact_sha():
    text = _workflow_text()
    assert "^[0-9a-fA-F]{40}$" in text
    assert 'sha="$WIRELOG_VERSION"' in text
    assert "git ls-remote" in text
