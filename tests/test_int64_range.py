# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""An integer that does not fit its 64-bit lane is refused, not cut (#223).

ctypes keeps the low 64 bits of an out-of-range int without an error, so
before this check `2**64 + 7` was stored as 7, and removing it removed
the row 7.
"""

from __future__ import annotations

import ctypes
from collections.abc import Iterator
from fractions import Fraction

import pytest

import pyrewire.session as session_mod
from pyrewire import CompoundArg, EasySession, Program, Session, TypedRowError
from pyrewire._core.lanes import decode_lane, encode_lane
from pyrewire._ffi._enums import ColumnType

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
# Cut to 64 bits, these become -2**63, 7, 0 and 2**63 - 1.
OUTSIDE = [2**63, 2**64 + 7, 2**70, INT64_MIN - 1]
SIGNED = "does not fit in a signed 64-bit lane"
UNSIGNED = "does not fit in an unsigned 64-bit lane"

SRC = ".decl n(a: int64)\n"
INT32_SRC = ".decl n(a: int32)\n.decl o(a: int32)\no(X) :- n(X).\n"


@pytest.fixture
def session() -> Iterator[Session]:
    with Program.from_string(SRC) as prog, Session(prog) as s:
        yield s


def _rows(s: Session) -> list[tuple[object, ...]]:
    return sorted(s.source_rows("n", max_rows=20))


# --- typed lanes -----------------------------------------------------------


@pytest.mark.parametrize("value", OUTSIDE)
@pytest.mark.parametrize(
    "column_type", [ColumnType.INT64, ColumnType.INT32, ColumnType.STRING, ColumnType.BOOL]
)
def test_encode_lane_refuses_integers_outside_int64(value, column_type):
    with pytest.raises(ValueError, match=SIGNED):
        encode_lane(value, column_type)


def test_encode_lane_checks_the_range_of_an_index_type():
    class Indexed:
        def __index__(self) -> int:
            return 2**63

    with pytest.raises(ValueError, match=SIGNED):
        encode_lane(Indexed(), ColumnType.INT64)
    assert encode_lane(Indexed(), ColumnType.UINT64) == 2**63


@pytest.mark.parametrize("value", [-1, 2**64])
@pytest.mark.parametrize("column_type", [ColumnType.UINT64, ColumnType.UINT32])
def test_encode_lane_refuses_integers_outside_uint64(value, column_type):
    with pytest.raises(ValueError, match=UNSIGNED):
        encode_lane(value, column_type)


@pytest.mark.parametrize("value", [2.0**63, float("inf"), Fraction(10**400, 1)])
def test_encode_lane_refuses_float_likes_outside_int64(value):
    with pytest.raises(ValueError):
        encode_lane(value, ColumnType.INT64)


def test_encode_lane_names_the_size_of_an_unprintable_integer():
    """`str()` of an int this long raises an unrelated ValueError."""
    with pytest.raises(ValueError, match=SIGNED):
        encode_lane(10**5000, ColumnType.INT64)


@pytest.mark.parametrize(
    "value, column_type",
    [
        (INT64_MIN, ColumnType.INT64),
        (INT64_MAX, ColumnType.INT64),
        (-(2.0**63), ColumnType.INT64),
        (0, ColumnType.UINT64),
        (2**63 + 5, ColumnType.UINT64),
        (2**64 - 1, ColumnType.UINT64),
    ],
)
def test_encode_lane_accepts_the_whole_range(value, column_type):
    assert decode_lane(encode_lane(value, column_type), column_type) == value


@pytest.mark.parametrize("value", OUTSIDE)
def test_insert_typed_refuses_the_whole_call(session, value):
    with pytest.raises(ValueError, match=SIGNED):
        session.insert_typed("n", [(1,), (value,)])
    assert _rows(session) == []


@pytest.mark.parametrize("value", OUTSIDE)
def test_remove_typed_refuses_the_whole_call(session, value):
    stored = [(0,), (7,), (INT64_MAX,), (INT64_MIN,)]
    session.insert_typed("n", stored)
    with pytest.raises(ValueError, match=SIGNED):
        session.remove_typed("n", [(7,), (value,)])
    assert _rows(session) == sorted(stored)


def test_typed_rows_accept_the_int64_bounds(session):
    bounds = [(INT64_MIN,), (INT64_MAX,)]
    session.insert_typed("n", bounds)
    assert _rows(session) == bounds
    session.remove_typed("n", bounds)
    assert _rows(session) == []


@pytest.mark.parametrize("value", OUTSIDE)
def test_insert_typed_refuses_a_cut_value_in_an_int32_column(value):
    with Program.from_string(INT32_SRC) as prog, Session(prog) as s:
        with pytest.raises(ValueError, match=SIGNED):
            s.insert_typed("n", [(1,), (value,)])
        assert s.step_typed() == []


def test_the_engine_still_judges_the_int32_range():
    with Program.from_string(INT32_SRC) as prog, Session(prog) as s:
        with pytest.raises(TypedRowError):
            s.insert_typed("n", [(2**40,)])


# --- EasySession -----------------------------------------------------------


@pytest.mark.parametrize("value", OUTSIDE)
@pytest.mark.parametrize("method", ["insert", "insert_with_dedupe"])
def test_easy_insert_refuses_integers_outside_int64(method, value):
    with EasySession(SRC) as s:
        with pytest.raises(ValueError, match=SIGNED):
            getattr(s, method)("n", [value])
        assert s.source_rows("n", max_rows=20) == []
        s.insert("n", [1])  # the session stays usable
        assert s.source_rows("n", max_rows=20) == [(1,)]


@pytest.mark.parametrize("value", OUTSIDE)
def test_easy_remove_refuses_integers_outside_int64(value):
    stored = sorted([(0,), (7,), (INT64_MAX,), (INT64_MIN,)])
    with EasySession(SRC) as s:
        for row in stored:
            s.insert("n", row)
        with pytest.raises(ValueError, match=SIGNED):
            s.remove("n", [value])
        assert sorted(s.source_rows("n", max_rows=20)) == stored


@pytest.mark.parametrize("value", [INT64_MIN, INT64_MAX])
def test_easy_session_accepts_the_int64_bounds(value):
    with EasySession(SRC) as s:
        s.insert("n", [value])
        assert s.source_rows("n", max_rows=20) == [(value,)]
        s.remove("n", [value])
        assert s.source_rows("n", max_rows=20) == []


def test_easy_insert_refused_for_an_integer_interns_no_symbol():
    with EasySession(".decl r(name: symbol, a: int64)\n") as s:
        with pytest.raises(ValueError, match=SIGNED):
            s.insert("r", ["zzz", 2**70])
        assert s.lookup_symbol("zzz") is None
        s.insert("r", ["zzz", 7])
        assert s.source_rows("r", max_rows=20) == [("zzz", 7)]


def test_easy_row_strings_are_interned_in_column_order():
    with EasySession(".decl r(a: symbol, n: int64, b: symbol)\n") as s:
        s.insert("r", ["first", 1, "second"])
        assert s.source_rows("r", max_rows=20) == [("first", 1, "second")]
        first, second = s.lookup_symbol("first"), s.lookup_symbol("second")
        assert first is not None and second is not None and first < second


def test_easy_insert_accepts_a_compound_handle():
    """Handles are `uint64_t`; this fails if the engine starts setting bit 63."""
    with EasySession(SRC) as s:
        handle = s.make_compound("f", [CompoundArg(ColumnType.INT64, 1)]).handle
        s.insert("n", [handle])
        assert s.source_rows("n", max_rows=20) == [(handle,)]


# --- Session rows and batches ----------------------------------------------


@pytest.mark.parametrize("value", OUTSIDE)
@pytest.mark.parametrize("method", ["insert", "insert_batch"])
def test_session_insert_refuses_the_whole_call(session, method, value):
    with pytest.raises(ValueError, match=SIGNED):
        getattr(session, method)("n", [[1], [value]])
    assert _rows(session) == []
    getattr(session, method)("n", [[1]])  # the session stays usable
    assert _rows(session) == [(1,)]


@pytest.mark.parametrize("value", OUTSIDE)
@pytest.mark.parametrize("method", ["remove", "remove_batch"])
def test_session_remove_refuses_the_whole_call(session, method, value):
    stored = [(0,), (7,), (INT64_MAX,), (INT64_MIN,)]
    session.insert("n", stored)
    with pytest.raises(ValueError, match=SIGNED):
        getattr(session, method)("n", [[7], [value]])
    assert _rows(session) == sorted(stored)


@pytest.mark.parametrize("suffix", ["", "_batch"])
def test_session_rows_accept_the_int64_bounds(session, suffix):
    bounds = [(INT64_MIN,), (INT64_MAX,)]
    getattr(session, f"insert{suffix}")("n", bounds)
    assert _rows(session) == bounds
    getattr(session, f"remove{suffix}")("n", bounds)
    assert _rows(session) == []


@pytest.mark.parametrize("method", ["insert", "insert_batch"])
def test_session_rows_refuse_infinity(session, method):
    with pytest.raises(ValueError, match=SIGNED):
        getattr(session, method)("n", [[1], [float("inf")]])
    assert _rows(session) == []


@pytest.mark.parametrize("method", ["insert", "insert_batch"])
def test_untyped_rows_do_not_check_the_int32_range(method):
    with Program.from_string(INT32_SRC) as prog, Session(prog) as s:
        getattr(s, method)("n", [[2**40]])
        assert s.step() == [("o", (2**40,), 1)]


def test_insert_batch_checks_lists_without_numpy(session, monkeypatch):
    monkeypatch.setattr(session_mod, "_np", None)
    with pytest.raises(ValueError, match=SIGNED):
        session.insert_batch("n", [[2**63]])
    assert _rows(session) == []


@pytest.mark.parametrize(
    "value, dtype",
    [
        (2**63, "uint64"),
        (2**64 - 1, "uint64"),
        (2**63, ">u8"),
        (2**63, object),
        (INT64_MIN - 1, object),
        (2**70, object),
        (float("inf"), object),
        (2**70, "str"),
        (2**70, "bytes"),
        (complex(1e30, 1), "complex128"),
        (complex("nan"), "complex64"),
        (2.0**63, "float32"),
        (2.0**63, "float64"),
        (2.0**63, "longdouble"),
        *[
            (value, dtype)
            for value in (float("nan"), float("inf"), float("-inf"))
            for dtype in ("float16", "float32", "float64", "longdouble")
        ],
    ],
)
def test_arrays_refuse_values_outside_int64(session, value, dtype):
    np = pytest.importorskip("numpy")
    arr = np.array([[7], [value]], dtype=dtype)
    with pytest.raises(ValueError, match=SIGNED):
        session.insert_batch("n", arr)
    assert _rows(session) == []
    session.insert("n", [(7,), (INT64_MIN,)])  # what a cut value would remove
    with pytest.raises(ValueError, match=SIGNED):
        session.remove_batch("n", arr)
    assert _rows(session) == [(INT64_MIN,), (7,)]


@pytest.mark.parametrize(
    "value, dtype",
    [
        (INT64_MAX, "int64"),
        (INT64_MAX, "uint64"),
        (INT64_MAX, ">u8"),
        (INT64_MAX, object),
        (INT64_MIN, object),
        (INT64_MIN, "str"),
        (-(2.0**63), "float32"),
        (-(2.0**63), "float64"),
        (255, "uint8"),
        (True, "bool"),
    ],
)
def test_arrays_accept_values_inside_int64(session, value, dtype):
    np = pytest.importorskip("numpy")
    arr = np.array([[value]], dtype=dtype)
    session.insert_batch("n", arr)
    assert _rows(session) == [(int(value),)]
    session.remove_batch("n", arr)
    assert _rows(session) == []


@pytest.mark.parametrize("dtype", ["uint64", object])
def test_masked_arrays_are_checked_on_the_data_that_is_sent(session, dtype):
    """The mask is not consulted, so a masked cell is stored like any other."""
    np = pytest.importorskip("numpy")
    mask = [[False], [True]]
    session.insert_batch("n", np.ma.array([[1], [2]], dtype=dtype, mask=mask))
    assert _rows(session) == [(1,), (2,)]
    with pytest.raises(ValueError, match=SIGNED):
        session.insert_batch("n", np.ma.array([[1], [2**63]], dtype=dtype, mask=mask))
    assert _rows(session) == [(1,), (2,)]


@pytest.mark.parametrize("dtype", ["int64", "uint64", "float64", object])
def test_empty_arrays_are_a_noop(session, dtype):
    np = pytest.importorskip("numpy")
    session.insert_batch("n", np.empty((0, 1), dtype=dtype))
    assert _rows(session) == []


def test_int64_arrays_are_passed_without_a_copy(session):
    np = pytest.importorskip("numpy")
    arr = np.arange(6, dtype=np.int64).reshape(3, 2)
    seen: list[int | None] = []

    def fake(handle, relation, buf, nrows, ncols):
        seen.append(ctypes.cast(buf, ctypes.c_void_p).value)
        return 0

    session._batch_iud("n", arr, fake)
    assert seen == [arr.ctypes.data]
