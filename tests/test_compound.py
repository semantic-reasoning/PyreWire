# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `pyrewire.compound` (#23)."""

from __future__ import annotations

import ctypes
from decimal import Decimal

import pytest

from pyrewire._core.errors import (
    CompoundBusyError,
    CompoundSaturatedError,
    ExecError,
)
from pyrewire._ffi import LIB
from pyrewire._ffi._enums import ColumnType, ErrorCode
from pyrewire.compound import Compound, CompoundArg
from pyrewire.program import Program
from pyrewire.session import EasySession, Session

# ----------------------------------------------------------------------
# CompoundArg
# ----------------------------------------------------------------------


def test_compound_arg_to_struct_roundtrip():
    a = CompoundArg(ColumnType.INT32, 42)
    s = a.to_struct()
    assert int(s.type) == int(ColumnType.INT32)
    assert int(s.value) == 42


def test_compound_arg_string_value_is_intern_id():
    """`value` for a `STRING` column is the intern id, not the string."""
    a = CompoundArg(ColumnType.STRING, 7)
    assert a.to_struct().value == 7


# ----------------------------------------------------------------------
# CompoundArg value range (#226)
# ----------------------------------------------------------------------


@pytest.mark.parametrize("column_type", [ColumnType.INT64, ColumnType.STRING, ColumnType.INT32])
@pytest.mark.parametrize("value", [2**63, 2**64 + 7, -(2**63) - 1, 2**70])
def test_a_value_outside_the_signed_lane_is_refused(column_type, value):
    with pytest.raises(ValueError, match="signed 64-bit lane"):
        CompoundArg(column_type, value).to_struct()


@pytest.mark.parametrize("value", [-(2**63), 2**63 - 1, 0, -1])
def test_the_signed_lane_limits_pass_unchanged(value):
    assert CompoundArg(ColumnType.INT64, value).to_struct().value == value


@pytest.mark.parametrize(
    ("value", "sent"),
    [(2**63 + 5, 2**63 + 5 - 2**64), (2**64 - 1, -1), (2**63 - 1, 2**63 - 1), (0, 0)],
)
@pytest.mark.parametrize("column_type", [ColumnType.UINT64, ColumnType.UINT32])
def test_an_unsigned_value_is_sent_as_the_same_64_bits(column_type, value, sent):
    assert CompoundArg(column_type, value).to_struct().value == sent


@pytest.mark.parametrize("value", [2**64, -1])
@pytest.mark.parametrize("column_type", [ColumnType.UINT64, ColumnType.UINT32])
def test_a_value_outside_the_unsigned_lane_is_refused(column_type, value):
    with pytest.raises(ValueError, match="unsigned 64-bit lane"):
        CompoundArg(column_type, value).to_struct()


@pytest.mark.parametrize(
    ("column_type", "value"),
    [(ColumnType.INT32, 2**40), (ColumnType.BOOL, 7), (ColumnType.UINT32, 2**40)],
)
def test_a_narrow_column_width_is_not_checked(column_type, value):
    """Only the 64-bit lane is checked, as for typed rows (#223)."""
    assert CompoundArg(column_type, value).to_struct().value == value


def test_a_float_argument_is_refused_before_wirelog():
    with pytest.raises(ValueError, match="FLOAT"):
        CompoundArg(ColumnType.FLOAT, 1).to_struct()


def test_a_fractional_float_is_refused():
    with pytest.raises(ValueError, match="2.9"):
        CompoundArg(ColumnType.INT64, 2.9).to_struct()


def test_an_integral_float_is_accepted():
    assert CompoundArg(ColumnType.INT64, 3.0).to_struct().value == 3


def test_a_lossy_decimal_is_refused():
    with pytest.raises(ValueError, match="not exactly representable"):
        CompoundArg(ColumnType.INT64, Decimal(2**63 - 1)).to_struct()


@pytest.mark.parametrize("value", ["5", b"5"])
def test_a_str_or_bytes_value_is_refused(value):
    with pytest.raises(TypeError, match="intern"):
        CompoundArg(ColumnType.STRING, value).to_struct()


def test_a_value_with_only_int_is_refused():
    class OnlyInt:
        def __int__(self):
            return 5

    with pytest.raises(TypeError):
        CompoundArg(ColumnType.INT64, OnlyInt()).to_struct()  # type: ignore[arg-type]


@pytest.mark.parametrize(("value", "sent"), [(True, 1), (False, 0)])
def test_a_bool_value_is_sent_as_0_or_1(value, sent):
    assert CompoundArg(ColumnType.BOOL, value).to_struct().value == sent


def test_a_numpy_scalar_is_accepted():
    np = pytest.importorskip("numpy")
    assert CompoundArg(ColumnType.INT64, np.int64(-(2**63))).to_struct().value == -(2**63)
    assert CompoundArg(ColumnType.UINT64, np.uint64(2**64 - 1)).to_struct().value == -1


def test_a_raw_int_type_follows_the_same_rules():
    assert CompoundArg(int(ColumnType.INT64), 5).to_struct().value == 5  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="FLOAT"):
        CompoundArg(int(ColumnType.FLOAT), 1).to_struct()  # type: ignore[arg-type]


@pytest.mark.parametrize("raw_type", [99, -1, 2**32 + int(ColumnType.FLOAT)])
def test_an_unknown_type_is_refused(raw_type):
    with pytest.raises(ValueError, match="column type"):
        CompoundArg(raw_type, 1).to_struct()  # type: ignore[arg-type]


def _spy(calls, handle=0x77):
    def fake_make(_h, _functor, n, args, out):
        calls.append([int(args[i].value) for i in range(n.value)])
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = handle
        return int(ErrorCode.OK)

    return fake_make


def _open(kind):
    if kind == "easy":
        return EasySession(".decl x(a: int64)\n"), "wirelog_easy_make_compound"
    return Session(Program.from_string(".decl x(a: int64)\n")), "wirelog_session_make_compound"


@pytest.mark.parametrize("kind", ["easy", "session"])
@pytest.mark.parametrize(
    "args",
    [
        [CompoundArg(ColumnType.INT64, 2**64 + 7)],
        [CompoundArg(ColumnType.INT64, 1), CompoundArg(ColumnType.INT64, -(2**63) - 1)],
        [CompoundArg(ColumnType.INT64, 1), CompoundArg(ColumnType.FLOAT, 1)],
    ],
)
def test_make_compound_refuses_a_bad_argument_without_calling_wirelog(monkeypatch, kind, args):
    s, symbol = _open(kind)
    calls: list = []
    monkeypatch.setattr(LIB, symbol, _spy(calls))
    with s:
        with pytest.raises(ValueError):
            s.make_compound("f", args)
        assert calls == []
        assert s._compounds == []


@pytest.mark.parametrize("kind", ["easy", "session"])
def test_make_compound_passes_the_lane_limits_unchanged(monkeypatch, kind):
    s, symbol = _open(kind)
    calls: list = []
    monkeypatch.setattr(LIB, symbol, _spy(calls))
    with s:
        s.make_compound(
            "f",
            [
                CompoundArg(ColumnType.INT64, -(2**63)),
                CompoundArg(ColumnType.INT64, 2**63 - 1),
                CompoundArg(ColumnType.UINT64, 2**64 - 1),
            ],
        )
    assert calls == [[-(2**63), 2**63 - 1, -1]]


@pytest.mark.parametrize("kind", ["easy", "session"])
def test_the_engine_accepts_what_the_lane_rules_accept(kind):
    """wirelog has no API to read a compound's arguments back; the spy
    tests above show the values reach it unchanged."""
    s, _ = _open(kind)
    with s:
        for args in (
            [CompoundArg(ColumnType.INT64, -(2**63)), CompoundArg(ColumnType.INT64, 2**63 - 1)],
            [CompoundArg(ColumnType.UINT64, 2**63 + 5)],
            [CompoundArg(ColumnType.INT32, 2**40), CompoundArg(ColumnType.BOOL, 7)],
            [CompoundArg(ColumnType.UINT32, 2**40)],
        ):
            assert s.make_compound("f", args).handle != 0


@pytest.mark.parametrize("kind", ["easy", "session"])
@pytest.mark.parametrize(
    "arg", [CompoundArg(ColumnType.INT64, 2**64 + 7), CompoundArg(ColumnType.FLOAT, 1)]
)
def test_the_engine_is_not_reached_with_a_bad_argument(kind, arg):
    s, _ = _open(kind)
    with s:
        with pytest.raises(ValueError):
            s.make_compound("f", [arg])
        assert s._compounds == []


# ----------------------------------------------------------------------
# Compound wrapper basics
# ----------------------------------------------------------------------


def test_null_handle_rejected():
    s = EasySession(".decl x(a: int32)\n")
    try:
        with pytest.raises(ValueError):
            Compound(s, "f", 1, 0)
    finally:
        s.close()


def test_handle_accessible_until_session_closes():
    s = EasySession(".decl x(a: int32)\n")
    c = Compound(s, "f", 1, 0xDEAD)
    assert c.handle == 0xDEAD
    s.close()
    with pytest.raises(ValueError):
        _ = c.handle


def test_explicit_invalidate():
    s = EasySession(".decl x(a: int32)\n")
    try:
        c = Compound(s, "f", 1, 0xCAFE)
        c.invalidate()
        with pytest.raises(ValueError):
            _ = c.handle
    finally:
        s.close()


def test_repr_includes_state():
    s = EasySession(".decl x(a: int32)\n")
    try:
        c = Compound(s, "name", 2, 0x100)
        r = repr(c)
        assert "name/2" in r
        c.invalidate()
        assert "invalid" in repr(c)
    finally:
        s.close()


def test_session_drop_invalidates_via_weakref():
    s = EasySession(".decl x(a: int32)\n")
    c = Compound(s, "f", 1, 0x123)
    del s
    import gc

    gc.collect()
    with pytest.raises(ValueError):
        _ = c.handle


# ----------------------------------------------------------------------
# EasySession.make_compound — happy path + error mapping
# ----------------------------------------------------------------------


def test_easy_make_compound_succeeds(monkeypatch):
    """Forward a known handle through `wirelog_easy_make_compound`."""

    def fake_make(_h, _functor, _n, _args, out):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 0xABCD
        return int(ErrorCode.OK)

    monkeypatch.setattr(LIB, "wirelog_easy_make_compound", fake_make)
    with EasySession(".decl x(a: int32)\n") as s:
        c = s.make_compound("pair", [CompoundArg(ColumnType.INT32, 1)])
        assert c.handle == 0xABCD
        assert c.functor == "pair"
        assert c.arity == 1


def test_easy_make_compound_null_handle_raises(monkeypatch):
    """An rc=OK + 0 handle is treated as ExecError."""

    def fake_make(_h, _functor, _n, _args, out):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 0
        return int(ErrorCode.OK)

    monkeypatch.setattr(LIB, "wirelog_easy_make_compound", fake_make)
    with EasySession(".decl x(a: int32)\n") as s:
        with pytest.raises(ExecError):
            s.make_compound("p", [CompoundArg(ColumnType.INT32, 1)])


def test_easy_make_compound_busy_surfaces(monkeypatch):
    def fake_make(_h, _functor, _n, _args, _out):
        return int(ErrorCode.COMPOUND_BUSY)

    monkeypatch.setattr(LIB, "wirelog_easy_make_compound", fake_make)
    with EasySession(".decl x(a: int32)\n") as s:
        with pytest.raises(CompoundBusyError):
            s.make_compound("p", [CompoundArg(ColumnType.INT32, 1)])


def test_easy_make_compound_saturated_surfaces(monkeypatch):
    def fake_make(_h, _functor, _n, _args, _out):
        return int(ErrorCode.COMPOUND_SATURATED)

    monkeypatch.setattr(LIB, "wirelog_easy_make_compound", fake_make)
    with EasySession(".decl x(a: int32)\n") as s:
        with pytest.raises(CompoundSaturatedError):
            s.make_compound("p", [CompoundArg(ColumnType.INT32, 1)])


def test_easy_compounds_invalidated_on_close(monkeypatch):
    def fake_make(_h, _functor, _n, _args, out):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 0xFEED
        return int(ErrorCode.OK)

    monkeypatch.setattr(LIB, "wirelog_easy_make_compound", fake_make)
    s = EasySession(".decl x(a: int32)\n")
    c = s.make_compound("p", [CompoundArg(ColumnType.INT32, 1)])
    s.close()
    with pytest.raises(ValueError):
        _ = c.handle


# ----------------------------------------------------------------------
# Session.make_compound mirrors the EasySession behaviour
# ----------------------------------------------------------------------


def _simple_program() -> Program:
    return Program.from_string(".decl x(a: int32)\n")


def test_session_make_compound_succeeds(monkeypatch):
    def fake_make(_h, _functor, _n, _args, out):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 0x4242
        return int(ErrorCode.OK)

    monkeypatch.setattr(LIB, "wirelog_session_make_compound", fake_make)
    prog = _simple_program()
    with Session(prog) as s:
        c = s.make_compound("p", [CompoundArg(ColumnType.INT32, 1)])
        assert c.handle == 0x4242


def test_session_compounds_invalidated_on_close(monkeypatch):
    def fake_make(_h, _functor, _n, _args, out):
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 0x55
        return int(ErrorCode.OK)

    monkeypatch.setattr(LIB, "wirelog_session_make_compound", fake_make)
    prog = _simple_program()
    s = Session(prog)
    c = s.make_compound("p", [CompoundArg(ColumnType.INT32, 1)])
    s.close()
    with pytest.raises(ValueError):
        _ = c.handle


def test_session_make_compound_empty_args(monkeypatch):
    def fake_make(_h, _functor, n, _args, out):
        assert int(n.value if hasattr(n, "value") else n) == 0
        ctypes.cast(out, ctypes.POINTER(ctypes.c_uint64))[0] = 0xA
        return int(ErrorCode.OK)

    monkeypatch.setattr(LIB, "wirelog_session_make_compound", fake_make)
    prog = _simple_program()
    with Session(prog) as s:
        c = s.make_compound("p", [])
        assert c.handle == 0xA
        assert c.arity == 0
