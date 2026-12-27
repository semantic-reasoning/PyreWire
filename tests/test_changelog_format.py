# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Regression: `CHANGELOG.md` must stay in sync with the project version (#37).

A release is "ready" when the topmost dated section in `CHANGELOG.md`
matches the version in `pyproject.toml`. The `[Unreleased]` section
is allowed (and encouraged) but is ignored for the equality check.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


_HEADING_RE = re.compile(r"^##\s+\[([^\]]+)\](?:\s+-\s+\S+)?\s*$", re.MULTILINE)
# pyproject.toml is structured; parse only the `version = "..."` field so
# this test stays independent of optional TOML parser availability.
_VERSION_RE = re.compile(r'^version\s*=\s*"([^"]+)"\s*$', re.MULTILINE)


def _project_version() -> str:
    text = (_repo_root() / "pyproject.toml").read_text(encoding="utf-8")
    match = _VERSION_RE.search(text)
    if match is None:
        raise AssertionError('pyproject.toml has no `version = "..."` line')
    return match.group(1)


def _is_nightly_dev_version(version: str) -> bool:
    major, minor, patch, *_ = version.split(".") + ["", "", ""]
    return patch == "99" and major.isdigit() and minor.isdigit()


def _topmost_released_version(changelog_text: str) -> str | None:
    for match in _HEADING_RE.finditer(changelog_text):
        version = match.group(1).strip()
        if version.lower() == "unreleased":
            continue
        return version
    return None


def _section(changelog_text: str, heading: str) -> str:
    match = re.search(rf"^##\s+\[{re.escape(heading)}\].*$", changelog_text, re.MULTILINE)
    assert match is not None, f"CHANGELOG missing [{heading}] section"
    section_start = match.start()
    search_start = match.end()
    next_heading = re.search(r"^##\s+", changelog_text[search_start:], re.MULTILINE)
    end = len(changelog_text)
    if next_heading is not None:
        end = search_start + next_heading.start()
    return changelog_text[slice(section_start, end)].strip()


def test_changelog_file_exists():
    assert (_repo_root() / "CHANGELOG.md").is_file()


def test_topmost_released_section_matches_pyproject():
    project_version = _project_version()
    if _is_nightly_dev_version(project_version):
        pytest.skip(
            f"{project_version} tracks wirelog main/nightly and is not a released changelog section"
        )

    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    top = _topmost_released_version(changelog)
    assert top is not None, "CHANGELOG must have at least one released section"
    assert top == project_version, (
        f"CHANGELOG topmost release {top!r} does not match "
        f"pyproject.toml version {project_version!r}"
    )


def test_changelog_keep_a_changelog_intro_present():
    text = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "Keep a Changelog" in text


def test_120_release_notes_document_wirelog_pin():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.2.0")
    assert _section(changelog, "Unreleased") == "## [Unreleased]"
    assert "## [1.2.0] - 2026-12-27" in section

    assert "wirelog" in section
    assert "v0.74.0" in section
    assert "2baaa42ac0fbfb815682b3fb607aee1624d2978c" in section
    assert "minimum compatible runtime wirelog version is raised from" in section
    assert "`0.52.0` to `0.74.0`" in " ".join(section.split())
    assert "remains `0.52.0`" not in section
    assert "stays `0.52.0`" not in section


def test_120_release_notes_document_source_visit():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.2.0")

    assert section.index("### Added") < section.index("### Changed")
    added = section.split("### Added", 1)[1].split("### Changed", 1)[0]
    for required in (
        "source_visit",
        "source_rows",
        "SourceVisitResult",
        "SourceQueryStatus",
        "SourceQueryError",
        "0.73.0",
        "WirelogVersionError",
        "examples/source_visit.py",
    ):
        assert required in added, required


def test_120_release_notes_document_source_inspection():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.2.0")

    added = section.split("### Added", 1)[1].split("### Changed", 1)[0]
    for required in (
        "source_count",
        "source_key_exists",
        "source_validate",
        "lookup_symbol",
        "AsyncEasySession",
        "0.72.0",
        "examples/source_inspection.py",
        "#208",
    ):
        assert required in added, required


def test_114_release_notes_include_engine_refresh():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.1.4")
    assert "## [1.1.4] - 2026-11-25" in section

    assert "wirelog" in section
    assert "v0.72.0" in section
    assert "a782f54cdc13fa36dafb98ec4c80901cf240d3fe" in section
    assert "minimum compatible runtime wirelog version remains `0.52.0`" in section
    assert "PyreWire public API is unchanged" in section
    assert "pypa/cibuildwheel@v4.3.5" in section


def test_112_release_notes_include_engine_refresh():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.1.2")
    assert "## [1.1.2] - 2026-09-22" in section

    assert "wirelog" in section
    assert "v0.70.0" in section
    assert "c353350232c35356b34085abf5780a2fcb81e80f" in section
    assert "minimum compatible runtime wirelog version remains `0.52.0`" in section
    assert "PyreWire public API is unchanged" in section


def test_111_release_notes_include_engine_and_typed_api_changes():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.1.1")
    assert "## [1.1.1] - 2026-09-12" in section

    for expected in (
        "wirelog",
        "v0.62.0",
        "39a57cf3c4cdf02f97df0e951fe8ecea7a831e2c",
        "`Session`",
        "`insert_typed`",
        "`remove_typed`",
        "`snapshot_typed`",
        "`step_typed`",
        "`set_typed_delta_callback`",
        "`TypedRowError`",
        "`TypedErrorCode`",
        "`WirelogVersionError`",
        "`0.60.0`",
        "`0.52.0`",
        "`0.61.0`",
        "`A + (B * C)`",
        "`14` instead of `22`",
    ):
        assert expected in section


def test_100_release_notes_include_publishable_contract_facts():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    section = _section(changelog, "1.0.0")
    rendered_text = re.sub(r"\s+", " ", section)

    for expected in (
        "first stable release",
        "supported public API boundary",
        "v1.0.x as the security-supported release line",
        "Stable top-level exports now include",
        "incremental session classes: `EasySession` and `Session`",
        "batch execution classes: `BatchProgram` and `Result`",
        "Backward-incompatible changes require a new major version",
        "deprecated public APIs will remain available for at least one minor release",
        "CPython 3.11, 3.12, 3.13, and 3.14",
        "Linux `manylinux_2_28` `x86_64`",
        "macOS `arm64` only",
        "Windows `AMD64`",
        "Wheels bundle `libwirelog`",
        "Source distributions do not bundle `libwirelog`",
        "`WIRELOG_LIB`",
        "wirelog v0.50.0",
        "272edf3a24b25676f12c4b843d55510f5048dd2f",
        "minimum compatible runtime wirelog version is 0.44.0",
        "GitHub release automation extracts this exact tagged changelog section",
        "`EasySession`",
        "`Session`",
        "`BatchProgram`",
        "`Result`",
        "`Program`",
        "`Schema`",
        "`IRNode`",
        "`AsyncEasySession`",
        "`AsyncSession`",
        "`AsyncBatchProgram`",
        "`IOContext`",
        "`register_adapter`",
        "`unregister_adapter`",
        "`registered_schemes`",
        "`Compound`",
        "`ErrorCode`",
        "`WirelogError`",
        "`wirelog_version`",
        "`build_config`",
        "`Delta`",
    ):
        assert expected in rendered_text

    assert "AsyncSession` provides the async incremental session surface" in rendered_text

    for non_top_level in ("`Adapter`", "`check`", "`error_string`"):
        assert non_top_level not in section

    assert not re.search(r"AsyncEasySession[^.\n]*(?:step|snapshot)", section)
    assert "step and snapshot mirrors" not in section

    for stale in ("future-work", "forthcoming", "0.41.99", "universal2", "macOS Intel"):
        assert stale not in section


def test_changelog_distinguishes_wirelog_runtime_floor_from_validated_ref():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")
    release_100 = _section(changelog, "1.0.0")
    release_041 = _section(changelog, "0.41.0")
    rendered_041 = re.sub(r"\s+", " ", release_041)

    assert "became available once wirelog `0.44.0` was pinned" not in changelog
    assert "runtime wirelog `0.44.0` or newer" in release_041
    assert "validated against and bundles wirelog v0.50.0" in rendered_041
    assert "wirelog v0.50.0" in release_100
    assert "272edf3a24b25676f12c4b843d55510f5048dd2f" in release_100
    assert "minimum compatible runtime wirelog version is 0.44.0" in re.sub(
        r"\s+", " ", release_100
    )


def test_release_compare_links_are_tag_to_tag():
    changelog = (_repo_root() / "CHANGELOG.md").read_text(encoding="utf-8")

    assert (
        "[Unreleased]: https://github.com/semantic-reasoning/PyreWire/compare/v1.2.0...HEAD"
        in changelog
    )
    assert (
        "[1.2.0]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.4...v1.2.0"
        in changelog
    )
    assert (
        "[1.1.4]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.3...v1.1.4"
        in changelog
    )
    assert (
        "[1.1.2]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.1...v1.1.2"
        in changelog
    )
    assert (
        "[1.1.1]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.6...v1.1.1"
        in changelog
    )
    assert (
        "[1.0.6]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.5...v1.0.6"
        in changelog
    )
    assert (
        "[1.0.5]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.4...v1.0.5"
        in changelog
    )
    assert (
        "[1.0.3]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.2...v1.0.3"
        in changelog
    )
    assert (
        "[1.0.2]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.1...v1.0.2"
        in changelog
    )
    assert (
        "[1.0.1]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.0...v1.0.1"
        in changelog
    )
    assert (
        "[1.0.0]: https://github.com/semantic-reasoning/PyreWire/compare/v0.41.0...v1.0.0"
        in changelog
    )
