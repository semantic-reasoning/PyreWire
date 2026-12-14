# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `pyrewire._ffi._source`, the raw source-visit bindings (#205)."""

from __future__ import annotations

import ctypes

import pytest

import pyrewire._ffi._advanced  # noqa: F401  -- register session entry points
import pyrewire._ffi._easy  # noqa: F401  -- register easy entry points
from pyrewire import wirelog_version
from pyrewire._ffi import LIB
from pyrewire._ffi import _source as source_ffi
from pyrewire._ffi._enums import SourceQueryStatus
from pyrewire._ffi._types import EasySessionHandle, SessionHandle, SourceRowFn

needs_visit = pytest.mark.skipif(
    not source_ffi.has_source_visit_api(),
    reason="loaded libwirelog does not export the source visit entry points",
)


def _version_tuple() -> tuple[int, ...] | None:
    parts = wirelog_version().split(".")[:3]
    try:
        return tuple(int(p) for p in parts)
    except ValueError:
        return None


def test_status_enum_matches_header_values():
    assert [(m.name, int(m)) for m in SourceQueryStatus] == [
        ("OK", 0),
        ("INVALID_ARGUMENT", 1),
        ("UNKNOWN_RELATION", 2),
        ("UNSUPPORTED", 3),
        ("BUSY", 4),
        ("WORK_LIMIT", 5),
        ("OVERFLOW", 6),
        ("MEMORY", 7),
        ("INITIALIZATION_FAILED", 8),
        ("INTERNAL_ERROR", 9),
    ]


def test_source_row_fn_signature():
    assert SourceRowFn._restype_ is ctypes.c_bool
    assert list(SourceRowFn._argtypes_) == [
        ctypes.POINTER(ctypes.c_int64),
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]


def test_entry_points_named():
    assert source_ffi.SOURCE_VISIT_ENTRY_POINTS == (
        "wirelog_session_source_visit",
        "wirelog_easy_source_visit",
    )


def test_runtime_at_least_073_exports_visit():
    ver = _version_tuple()
    if ver is None or ver < (0, 73, 0):
        pytest.skip(f"runtime wirelog {wirelog_version()} predates 0.73.0")
    assert source_ffi.has_source_visit_api()


def test_missing_symbol_reports_no_api(monkeypatch):
    monkeypatch.setattr(
        source_ffi,
        "SOURCE_VISIT_ENTRY_POINTS",
        ("wirelog_session_source_visit", "wirelog_no_such_symbol_205"),
    )
    assert not source_ffi.has_source_visit_api()
    # Registration is a guarded no-op rather than an AttributeError.
    source_ffi._register()


@needs_visit
@pytest.mark.parametrize("name", source_ffi.SOURCE_VISIT_ENTRY_POINTS)
def test_signatures_attached(name):
    fn = getattr(LIB, name)
    assert fn.restype is ctypes.c_int
    assert fn.argtypes is not None
    assert fn.argtypes[1:] == [
        ctypes.c_char_p,
        ctypes.c_uint32,
        ctypes.c_uint64,
        SourceRowFn,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint64),
        ctypes.POINTER(ctypes.c_bool),
    ]


# --- raw calls against the real library -----------------------------------

_SRC = b".decl e(a: int64, b: int64)\n.decl f(x: float)\n.decl g(a: int64)\ng(1).\n"


@pytest.fixture
def easy():
    h = EasySessionHandle()
    assert LIB.wirelog_easy_open(_SRC, ctypes.byref(h)) == 0
    yield h
    LIB.wirelog_easy_close(h)


def _insert(h, a, b):
    arr = (ctypes.c_int64 * 2)(a, b)
    assert LIB.wirelog_easy_insert(h, b"e", arr, 2) == 0


def _visit(h, relation, ncols, max_rows, fn):
    visited = ctypes.c_uint64(99)
    complete = ctypes.c_bool(True)
    rc = LIB.wirelog_easy_source_visit(
        h, relation, ncols, max_rows, fn, None, ctypes.byref(visited), ctypes.byref(complete)
    )
    return rc, visited.value, complete.value


@needs_visit
def test_raw_visit_ok_stop_and_work_limit(easy):
    for i in range(3):
        _insert(easy, i, i + 10)
    rows: list[tuple[int, int]] = []

    @SourceRowFn
    def collect(lanes, ncols, _ud):
        rows.append(tuple(lanes[i] for i in range(ncols)))
        return True

    assert _visit(easy, b"e", 2, 100, collect) == (SourceQueryStatus.OK, 3, True)
    assert sorted(rows) == [(0, 10), (1, 11), (2, 12)]

    @SourceRowFn
    def stop(_lanes, _ncols, _ud):
        return False

    assert _visit(easy, b"e", 2, 100, stop) == (SourceQueryStatus.OK, 1, False)
    assert _visit(easy, b"e", 2, 2, collect) == (SourceQueryStatus.WORK_LIMIT, 2, False)


@needs_visit
def test_raw_visit_failure_statuses(easy):
    _insert(easy, 1, 2)

    @SourceRowFn
    def ok(_lanes, _ncols, _ud):
        return True

    assert _visit(easy, b"nope", 1, 10, ok)[0] == SourceQueryStatus.UNKNOWN_RELATION
    assert _visit(easy, b"e", 3, 10, ok)[0] == SourceQueryStatus.INVALID_ARGUMENT
    assert _visit(easy, b"f", 1, 10, ok)[0] == SourceQueryStatus.UNSUPPORTED
    assert _visit(easy, b"g", 1, 10, ok)[0] == SourceQueryStatus.UNSUPPORTED


@needs_visit
def test_raw_nested_visit_is_busy(easy):
    _insert(easy, 1, 2)
    inner: list[tuple[int, int, bool]] = []

    @SourceRowFn
    def ok(_lanes, _ncols, _ud):
        return True

    @SourceRowFn
    def outer(_lanes, _ncols, _ud):
        inner.append(_visit(easy, b"e", 2, 10, ok))
        return True

    assert _visit(easy, b"e", 2, 10, outer) == (SourceQueryStatus.OK, 1, True)
    assert inner == [(SourceQueryStatus.BUSY, 0, False)]


# --- count / key / validate / lookup (#208) ---------------------------------

needs_inspection = pytest.mark.skipif(
    not source_ffi.has_source_inspection_api(),
    reason="loaded libwirelog does not export the source inspection entry points",
)


def test_inspection_entry_points_named():
    assert source_ffi.SOURCE_INSPECTION_ENTRY_POINTS == (
        "wirelog_session_source_count",
        "wirelog_session_source_key_exists",
        "wirelog_session_source_validate",
        "wirelog_session_lookup_symbol",
        "wirelog_easy_source_count",
        "wirelog_easy_source_key_exists",
        "wirelog_easy_source_validate",
        "wirelog_easy_lookup_symbol",
    )


def test_runtime_at_least_072_exports_inspection():
    ver = _version_tuple()
    if ver is None or ver < (0, 72, 0):
        pytest.skip(f"runtime wirelog {wirelog_version()} predates 0.72.0")
    assert source_ffi.has_source_inspection_api()


def test_missing_inspection_symbol_reports_no_api(monkeypatch):
    monkeypatch.setattr(
        source_ffi,
        "SOURCE_INSPECTION_ENTRY_POINTS",
        ("wirelog_easy_source_count", "wirelog_no_such_symbol_208"),
    )
    assert not source_ffi.has_source_inspection_api()
    # The visit family is judged on its own predicate.
    assert source_ffi.has_source_visit_api() == all(
        hasattr(LIB, n) for n in source_ffi.SOURCE_VISIT_ENTRY_POINTS
    )
    source_ffi._register()


_INSPECTION_TAILS = {
    "source_count": [
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.c_uint32,
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_uint64),
    ],
    "source_key_exists": [
        ctypes.c_char_p,
        ctypes.c_int64,
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_bool),
    ],
    "source_validate": [ctypes.c_char_p, ctypes.c_uint32],
    "lookup_symbol": [
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.c_int64),
        ctypes.POINTER(ctypes.c_bool),
    ],
}


@needs_inspection
@pytest.mark.parametrize("name", source_ffi.SOURCE_INSPECTION_ENTRY_POINTS)
def test_inspection_signatures_attached(name):
    fn = getattr(LIB, name)
    assert fn.restype is ctypes.c_int
    handle = SessionHandle if name.startswith("wirelog_session_") else EasySessionHandle
    suffix = name.removeprefix("wirelog_session_").removeprefix("wirelog_easy_")
    assert fn.argtypes == [handle, *_INSPECTION_TAILS[suffix]]


def _count(h, relation, lanes, max_rows=100, ncols=None):
    arr = (ctypes.c_int64 * max(len(lanes), 1))(*lanes)
    out = ctypes.c_uint64(99)
    rc = LIB.wirelog_easy_source_count(
        h, relation, arr, len(lanes) if ncols is None else ncols, max_rows, ctypes.byref(out)
    )
    return rc, out.value


def _key(h, relation, key, max_rows=100):
    out = ctypes.c_bool(True)
    rc = LIB.wirelog_easy_source_key_exists(h, relation, key, max_rows, ctypes.byref(out))
    return rc, out.value


def _lookup(fn, h, text):
    out_id = ctypes.c_int64(99)
    found = ctypes.c_bool(True)
    rc = fn(h, text, ctypes.byref(out_id), ctypes.byref(found))
    return rc, out_id.value, found.value


@needs_inspection
def test_raw_easy_count_key_validate(easy):
    _insert(easy, 1, 2)
    _insert(easy, 1, 2)
    _insert(easy, 3, 4)
    assert _count(easy, b"e", [1, 2]) == (SourceQueryStatus.OK, 2)
    assert _count(easy, b"e", [9, 9]) == (SourceQueryStatus.OK, 0)
    assert _count(easy, b"e", [1, 2], max_rows=1) == (SourceQueryStatus.WORK_LIMIT, 0)
    assert _count(easy, b"e", [1, 2], ncols=0)[0] == SourceQueryStatus.INVALID_ARGUMENT
    assert _count(easy, b"e", [1])[0] == SourceQueryStatus.INVALID_ARGUMENT
    assert _key(easy, b"e", 3) == (SourceQueryStatus.OK, True)
    assert _key(easy, b"e", 7) == (SourceQueryStatus.OK, False)
    assert _key(easy, b"nope", 7) == (SourceQueryStatus.UNKNOWN_RELATION, False)
    assert LIB.wirelog_easy_source_validate(easy, b"e", 2) == SourceQueryStatus.OK
    assert LIB.wirelog_easy_source_validate(easy, b"e", 0) == SourceQueryStatus.INVALID_ARGUMENT
    assert LIB.wirelog_easy_source_validate(easy, b"g", 1) == SourceQueryStatus.UNSUPPORTED


@needs_inspection
def test_raw_easy_lookup_does_not_intern(easy):
    miss = _lookup(LIB.wirelog_easy_lookup_symbol, easy, b"ghost-208")
    assert miss == (SourceQueryStatus.OK, -1, False)
    assert _lookup(LIB.wirelog_easy_lookup_symbol, easy, b"ghost-208") == miss
    sid = LIB.wirelog_easy_intern(easy, b"ghost-208")
    assert _lookup(LIB.wirelog_easy_lookup_symbol, easy, b"ghost-208") == (
        SourceQueryStatus.OK,
        sid,
        True,
    )


@needs_inspection
def test_raw_session_lookup_reads_program_intern():
    from pyrewire import Program, Session

    with Program.from_string('.decl s(a: symbol)\ns("inline").\n') as prog, Session(prog) as sess:
        rc, sid, found = _lookup(LIB.wirelog_session_lookup_symbol, sess._handle, b"inline")
        assert (rc, found) == (SourceQueryStatus.OK, True)
        assert sid >= 0
        assert _lookup(LIB.wirelog_session_lookup_symbol, sess._handle, b"ghost-208") == (
            SourceQueryStatus.OK,
            -1,
            False,
        )
        assert LIB.wirelog_session_source_validate(sess._handle, b"s", 1) == (
            SourceQueryStatus.UNSUPPORTED
        )
