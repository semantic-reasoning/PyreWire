# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Regression: every Python code block in `docs/semantics/*.md` must run.

Pages annotated with `# expected: <exception>` are allowed to raise
the named exception; everything else must complete cleanly.

A page that needs an optional wirelog capability declares it once with
an HTML comment, which the rendered page does not show:

    <!-- docs-test: requires source_visit -->

Its blocks are skipped when the loaded libwirelog lacks the capability.
Names come from `_CAPABILITIES`; an unknown name is an error, so a typo
can never quietly skip a page. A line that looks like an attempt at a
marker (`_MARKER_HINT_RE`) but is not a whole marker line, starting at
column 0, is an error too, so a misspelled marker never passes as no
marker at all.

The extractor is intentionally minimal — fenced ```python``` blocks
only, no doctest, no special syntax. Each block runs in its own
`exec()` namespace so blocks don't leak state between each other.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

# If pyrewire cannot import (e.g. local libwirelog version mismatch),
# skip the entire semantics-block test module rather than turning every
# parametrized case into an opaque collection failure.
try:
    import pyrewire as _pyrewire  # noqa: F401
except Exception as _exc:  # noqa: BLE001
    pytest.skip(
        f"pyrewire not importable in this env: {_exc}",
        allow_module_level=True,
    )

from pyrewire._ffi._source import (  # noqa: E402  -- after the import guard
    SOURCE_INSPECTION_MIN_WIRELOG,
    SOURCE_VISIT_MIN_WIRELOG,
)

_SEMANTICS_DIR = Path(__file__).resolve().parent.parent.parent / "docs" / "semantics"

_FENCE_RE = re.compile(r"^```python\s*$", re.MULTILINE)
_END_RE = re.compile(r"^```\s*$", re.MULTILINE)
# Only `# expected: <SomeCamelCaseExceptionName>` activates the
# "must raise" path; anything else (`# expected: row stays …`) is
# free-form commentary the test ignores.
_EXPECTED_RE = re.compile(r"^\s*#\s*expected:\s*([A-Z][A-Za-z0-9_]*)\s*$", re.MULTILINE)
_REQUIRES_RE = re.compile(r"^<!--\s*docs-test:\s*requires\s+(.*?)\s*-->\s*$", re.MULTILINE)
# Anything that looks like an attempt at a marker: a comment that opens
# with a marker name, or a marker name followed by a colon, in any of
# the spellings doc/docs, test/tests and `-`, `_`, ` ` or nothing between.
# Every line it finds must be a whole, well-formed marker line, so a
# misspelled or indented one is an error instead of being read as "no
# requirements". Prose that only mentions "the docs test" is left alone.
_MARKER_NAME = r"docs?[-_ ]?tests?"
_MARKER_HINT_RE = re.compile(
    rf"<!--\s*{_MARKER_NAME}\b|\b{_MARKER_NAME}\s*:",
    re.IGNORECASE,
)

# capability -> (predicate name in `pyrewire._ffi._source`, wirelog floor).
# The predicate is looked up at call time so tests can monkeypatch it. The
# floors are the constants the runtime's own version errors use (#214).
_CAPABILITIES: dict[str, tuple[str, str]] = {
    "source_visit": ("has_source_visit_api", SOURCE_VISIT_MIN_WIRELOG),
    "source_inspection": ("has_source_inspection_api", SOURCE_INSPECTION_MIN_WIRELOG),
}
# Methods whose use in a block requires the page to declare a capability.
_CAPABILITY_CALLS: dict[str, tuple[str, ...]] = {
    "source_visit": ("source_visit", "source_rows"),
    "source_inspection": (
        "source_count",
        "source_key_exists",
        "source_validate",
        "lookup_symbol",
    ),
}
# A capability that implies others: every wirelog with the source visit
# (0.73.0) also has the source inspection calls (0.72.0).
_IMPLIES: dict[str, tuple[str, ...]] = {"source_visit": ("source_inspection",)}


def _page_requirements(text: str) -> tuple[str, ...]:
    """Return the capabilities a page declares, in declaration order.

    Raises:
        ValueError: A line looks like an attempt at a marker, such as
            `<!-- doc-test requires ... -->`, but is not a whole
            `<!-- docs-test: requires ... -->` line.
        LookupError: A declared name is not in `_CAPABILITIES`.
    """
    for line in text.splitlines():
        if _MARKER_HINT_RE.search(line) and not _REQUIRES_RE.fullmatch(line):
            raise ValueError(f"malformed docs-test marker: {line!r}")
    names: list[str] = []
    for match in _REQUIRES_RE.finditer(text):
        for raw in match.group(1).split(","):
            name = raw.strip()
            if name not in _CAPABILITIES:
                raise LookupError(f"unknown docs-test capability: {name!r}")
            if name not in names:
                names.append(name)
    return tuple(names)


def _capability_available(name: str) -> bool:
    from pyrewire._ffi import _source  # noqa: WPS433

    predicate_name, _floor = _CAPABILITIES[name]
    return bool(getattr(_source, predicate_name)())


def _skip_unless_available(page: Path) -> None:
    for name in _page_requirements(page.read_text(encoding="utf-8")):
        if not _capability_available(name):
            floor = _CAPABILITIES[name][1]
            pytest.skip(f"{page.name} needs {name} (wirelog >= {floor})")


def _extract_blocks(text: str) -> list[tuple[str, str | None]]:
    """Return (code, expected_exception_name_or_None) for every
    fenced ```python``` block."""
    blocks: list[tuple[str, str | None]] = []
    pos = 0
    while True:
        start = _FENCE_RE.search(text, pos)
        if start is None:
            return blocks
        body_start = start.end() + 1  # skip the newline after ```python
        end = _END_RE.search(text, body_start)
        if end is None:
            return blocks
        code = text[body_start : end.start()]  # noqa: E203
        m = _EXPECTED_RE.search(code)
        expected = m.group(1) if m else None
        blocks.append((code, expected))
        pos = end.end()


def _semantics_pages() -> list[Path]:
    if not _SEMANTICS_DIR.is_dir():
        return []
    return sorted(_SEMANTICS_DIR.glob("*.md"))


def _block_param_id(page: Path, idx: int) -> str:
    return f"{page.name}#{idx}"


_PARAMS: list[tuple[Path, int, str, str | None]] = []
for _page in _semantics_pages():
    for _idx, (_code, _expected) in enumerate(_extract_blocks(_page.read_text(encoding="utf-8"))):
        _PARAMS.append((_page, _idx, _code, _expected))


@pytest.mark.parametrize(
    ("page", "idx", "code", "expected"),
    _PARAMS,
    ids=[_block_param_id(p, i) for (p, i, _c, _e) in _PARAMS],
)
def test_semantics_code_block_runs(page: Path, idx: int, code: str, expected: str | None) -> None:
    """Each block either runs cleanly or raises the documented exception."""
    _skip_unless_available(page)
    namespace: dict[str, object] = {"__name__": "__main__"}
    if expected is None:
        exec(compile(code, str(page), "exec"), namespace)
        return
    expected_cls = _resolve_exception(expected)
    try:
        exec(compile(code, str(page), "exec"), namespace)
    except expected_cls:
        return
    pytest.fail(f"{page.name} block #{idx} was expected to raise {expected!r} but did not")


def _resolve_exception(name: str) -> type[BaseException]:
    # Local import so the test file imports cleanly even if pyrewire's
    # error module changes shape.
    from pyrewire._core import errors  # noqa: WPS433

    cls = getattr(errors, name, None)
    if isinstance(cls, type) and issubclass(cls, BaseException):
        return cls
    # Fall back to stdlib (ValueError, TypeError, etc.).
    builtin = getattr(sys.modules["builtins"], name, None)
    if isinstance(builtin, type) and issubclass(builtin, BaseException):
        return builtin
    raise LookupError(f"unknown exception name in docs: {name!r}")


# --- capability markers (#209) ----------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("# Page\n\nno marker\n", ()),
        ("# Page\n\n<!-- docs-test: requires source_visit -->\n", ("source_visit",)),
        (
            "<!-- docs-test: requires source_visit, source_inspection -->\n",
            ("source_visit", "source_inspection"),
        ),
        (
            "<!--docs-test: requires source_inspection-->\n"
            "<!-- docs-test: requires source_inspection -->\n",
            ("source_inspection",),
        ),
    ],
)
def test_page_requirements_parse(text: str, expected: tuple[str, ...]) -> None:
    assert _page_requirements(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "<!-- docs-test: requires source_vist -->\n",
        "<!-- docs-test: requires source_visit, nope -->\n",
        "<!-- docs-test: requires  -->\n",
    ],
)
def test_page_requirements_reject_unknown_names(text: str) -> None:
    with pytest.raises(LookupError):
        _page_requirements(text)


@pytest.mark.parametrize(
    "text",
    [
        "  <!-- docs-test: requires source_visit -->\n",
        "<!-- docs-test: require source_visit -->\n",
        "<!-- docs-tests: requires source_visit -->\n",
        "<!-- Docs-Test: requires source_visit -->\n",
        "<!-- docs-test: requires source_visit\n",
        "See <!-- docs-test: requires source_visit --> here.\n",
        "<!-- docs-test: requires source_visit -->\n<!-- docs-test: skip -->\n",
        "<!-- doc-test: requires source_visit -->\n",
        "<!-- docs_test: requires source_visit -->\n",
        "<!-- docs test: requires source_visit -->\n",
        "<!-- docs-test requires source_visit -->\n",
        "<!--docstest requires source_visit-->\n",
    ],
)
def test_page_requirements_reject_malformed_markers(text: str) -> None:
    # A marker the parser does not recognise must not read as "no
    # requirements": the author would get no feedback (#214).
    with pytest.raises(ValueError, match="malformed docs-test marker"):
        _page_requirements(text)


@pytest.mark.parametrize(
    "text",
    [
        "The docs test runs every block on this page.\n",
        "Run `pytest tests/docs` to check the docs; tests: none needed.\n",
        "<!-- a plain comment about documentation tests -->\n",
    ],
)
def test_page_requirements_ignore_prose_about_docs_tests(text: str) -> None:
    # Only a comment that opens with a marker name, or a marker name
    # followed by a colon, counts as an attempt at a marker.
    assert _page_requirements(text) == ()


def test_every_page_marker_is_known() -> None:
    # Covers pages without python blocks too, where a typo would never
    # reach `test_semantics_code_block_runs`, and malformed markers,
    # which `_page_requirements` refuses.
    for page in _semantics_pages():
        _page_requirements(page.read_text(encoding="utf-8"))


def test_missing_capability_skips_the_page(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyrewire._ffi import _source

    page = _SEMANTICS_DIR / "source-visit.md"
    code, expected = _extract_blocks(page.read_text(encoding="utf-8"))[0]
    monkeypatch.setattr(_source, "has_source_visit_api", lambda: False)
    with pytest.raises(pytest.skip.Exception, match="source_visit"):
        test_semantics_code_block_runs(page, 0, code, expected)


def test_available_capability_does_not_skip(monkeypatch: pytest.MonkeyPatch) -> None:
    from pyrewire._ffi import _source

    monkeypatch.setattr(_source, "has_source_visit_api", lambda: True)
    _skip_unless_available(_SEMANTICS_DIR / "source-visit.md")


def _capability_closure(names: tuple[str, ...]) -> set[str]:
    out: set[str] = set()
    for name in names:
        out.add(name)
        out.update(_IMPLIES.get(name, ()))
    return out


def test_pages_using_optional_apis_declare_them() -> None:
    for page in _semantics_pages():
        text = page.read_text(encoding="utf-8")
        declared = _capability_closure(_page_requirements(text))
        for idx, (code, _expected) in enumerate(_extract_blocks(text)):
            for capability, calls in _CAPABILITY_CALLS.items():
                used = [c for c in calls if re.search(rf"\.{c}\(", code)]
                assert not used or capability in declared, (
                    f"{page.name} block #{idx} calls {used} but the page does not "
                    f"declare '<!-- docs-test: requires {capability} -->'"
                )
