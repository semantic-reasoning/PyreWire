# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""The user-facing docs name public import paths only (#213).

`docs/api-stability.md` says underscore modules such as `pyrewire._core`
are not stable API. `mkdocs build --strict` does not catch a link to one,
because mkdocstrings resolves the private path as an alias.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

# A dotted private path, or a private name imported from the package;
# dunders such as `pyrewire.__all__` are public.
_PRIVATE_PATH_RE = re.compile(r"\bpyrewire\._(?!_)\w+|\bfrom pyrewire import\b[^#]*\b_(?!_)\w+")

# Names the private modules on purpose, to say that they are not API.
_EXEMPT = {"docs/api-stability.md"}


def _pages() -> dict[str, str]:
    paths = [_ROOT / "README.md", *sorted((_ROOT / "docs").rglob("*.md"))]
    return {p.relative_to(_ROOT).as_posix(): p.read_text(encoding="utf-8") for p in paths}


@pytest.mark.parametrize(
    "text",
    [
        "[`ExecError`][pyrewire._core.errors.ExecError]",
        "::: pyrewire._core.errors.ExecError",
        "from pyrewire._ffi import LIB",
        "from pyrewire import _core",
        "from pyrewire import Session, _ffi",
    ],
)
def test_private_path_pattern_matches_private_modules(text: str) -> None:
    assert _PRIVATE_PATH_RE.search(text)


@pytest.mark.parametrize(
    "text",
    [
        "::: pyrewire.ExecError",
        "from pyrewire import __version__, make_safe_print_delta",
        "`pyrewire.__all__`",
        "`pyrewire.__version__`",
        "`src/pyrewire/_ffi/_loader.py`",
    ],
)
def test_private_path_pattern_allows_public_names_and_files(text: str) -> None:
    assert not _PRIVATE_PATH_RE.search(text)


def test_docs_name_no_private_import_path() -> None:
    pages = _pages()
    assert "docs/reference/errors.md" in pages
    assert _EXEMPT <= pages.keys()
    hits = [
        f"{name}:{number}: {line.strip()}"
        for name, text in pages.items()
        if name not in _EXEMPT
        for number, line in enumerate(text.splitlines(), start=1)
        if _PRIVATE_PATH_RE.search(line)
    ]
    assert not hits, "private import paths in the docs:\n" + "\n".join(hits)


def test_error_reference_documents_every_public_exception() -> None:
    # Imported here so that the path checks above run without libwirelog.
    import pyrewire

    page = (_ROOT / "docs/reference/errors.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"^::: pyrewire\.(\w+)$", page, re.MULTILINE))
    expected = {
        name
        for name in pyrewire.__all__
        if isinstance(getattr(pyrewire, name), type)
        and issubclass(getattr(pyrewire, name), pyrewire.WirelogError)
    } | {"SourceQueryStatus", "TypedErrorCode"}
    assert expected - documented == set()
