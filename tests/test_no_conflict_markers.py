# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""No tracked text file may keep a leftover merge-conflict marker.

A conflict resolved by hand can leave the markers inside a docstring or a
Markdown page, where nothing fails at import time and the text ends up in
the published API docs.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

_TEXT_SUFFIXES = {".py", ".pyi", ".md", ".toml", ".yml", ".yaml", ".cfg", ".txt", ".sh", ".ps1"}

# Built from parts so this file does not match itself. Only the opening and
# closing markers are checked: a bare "=======" line is also a Markdown
# heading underline.
_MARKER = re.compile(r"^\s*(" + "<" * 7 + "|" + ">" * 7 + r")( |$)")


def _tracked_text_files() -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=_REPO_ROOT,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    names = [n for n in out.decode("utf-8").split("\0") if n]
    return sorted(_REPO_ROOT / n for n in names if Path(n).suffix in _TEXT_SUFFIXES)


def test_tracked_text_files_have_no_conflict_markers():
    files = _tracked_text_files()
    # Guard against the listing silently matching nothing.
    assert len(files) >= 100
    found = []
    for path in files:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if _MARKER.match(line):
                found.append(f"{path.relative_to(_REPO_ROOT)}:{lineno}: {line.strip()}")
    assert not found, "leftover merge-conflict markers:\n" + "\n".join(found)
