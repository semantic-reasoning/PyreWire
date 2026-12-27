# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Adapter reads driven by a real `.input` directive (#225).

A cell the read callback could not convert used to leave the ctypes
callback as an exception, which ctypes prints and turns into 0, the
success code. wirelog then loaded an empty relation.
"""

from __future__ import annotations

import asyncio
import gc
import subprocess
import sys
import threading
import weakref
from collections.abc import Callable, Iterator
from typing import Any

import pytest

import pyrewire.io_adapter as io_adapter_mod
from pyrewire import (
    AsyncBatchProgram,
    BatchProgram,
    WirelogError,
    WirelogInternError,
    WirelogIOError,
)
from pyrewire.io_adapter import IOContext, register_adapter, unregister_adapter

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1

SCHEME = "pytest_read"
SRC = f"""
.decl n(a: int64)
.input n(io="{SCHEME}", filename="x")
.decl o(a: int64)
o(X) :- n(X).
"""

Read = Callable[[IOContext], Any]


@pytest.fixture
def adapter() -> Iterator[Callable[[Read], None]]:
    """Register `read` as the adapter behind `SRC`."""

    def register(read: Read) -> None:
        @register_adapter(SCHEME)
        class _Adapter:
            def read(self, ctx: IOContext) -> Any:
                return read(ctx)

    yield register
    unregister_adapter(SCHEME)


def _load(src: str = SRC, relation: str = "o") -> list[tuple[Any, ...]]:
    with BatchProgram.from_string(src) as program, program.evaluate() as result:
        return result.relation(relation)


def _raises(_ctx: IOContext) -> Any:
    raise RuntimeError("database is down")


REFUSED = {
    "none-cell": lambda _ctx: [[1], [None]],
    "text-cell": lambda _ctx: [[1], ["x"]],
    "infinite-cell": lambda _ctx: [[float("inf")]],
    "row-not-a-sequence": lambda _ctx: [[1], 5],
    "above-int64": lambda _ctx: [[1], [2**63]],
    "above-uint64": lambda _ctx: [[1], [2**64 + 7]],
    "below-int64": lambda _ctx: [[1], [INT64_MIN - 1]],
    "short-row": lambda _ctx: [[1], []],
    "long-row": lambda _ctx: [[1], [2, 3]],
    "rows-not-iterable": lambda _ctx: 5,
    "falsy-not-iterable": lambda _ctx: 0,
    "read-raises": _raises,
}


@pytest.mark.parametrize("method", ["load_input_files", "evaluate"])
@pytest.mark.parametrize("read", REFUSED.values(), ids=REFUSED.keys())
def test_a_refused_read_raises(adapter, read, method):
    adapter(read)
    with BatchProgram.from_string(SRC) as program:
        with pytest.raises(WirelogIOError):
            getattr(program, method)()


@pytest.mark.parametrize(
    "rows, expected",
    [
        ([[INT64_MIN], [INT64_MAX]], [(INT64_MIN,), (INT64_MAX,)]),
        ([(1,), (2,)], [(1,), (2,)]),
        ([["5"], [2.9], [True]], [(1,), (2,), (5,)]),
        (({"a": 1}.values() for _ in range(1)), [(1,)]),
        ([], []),
        (None, []),
    ],
    ids=["bounds", "tuples", "converted-by-int", "generator", "empty", "none"],
)
def test_an_accepted_read_loads_its_rows(adapter, rows, expected):
    adapter(lambda _ctx: rows)
    assert sorted(_load()) == expected


def test_numpy_results(adapter):
    np = pytest.importorskip("numpy")
    for rows, expected in (
        (np.array([[1], [2]]), [(1,), (2,)]),
        (np.array([[0]]), [(0,)]),
        (np.empty((0, 1), dtype=np.int64), []),
        ([[np.int32(3)]], [(3,)]),
    ):
        adapter(lambda _ctx, rows=rows: rows)
        assert sorted(_load()) == expected
        unregister_adapter(SCHEME)
    adapter(lambda _ctx: np.array([1, 2]))  # its rows are scalars
    with pytest.raises(WirelogIOError):
        _load()


def test_an_empty_row_fills_a_zero_column_relation(adapter):
    adapter(lambda _ctx: [[]])
    src = f'.decl z()\n.input z(io="{SCHEME}", filename="x")\n.decl o(a: int64)\no(1) :- z().\n'
    assert _load(src) == [(1,)]


@pytest.mark.parametrize(("text", "joins"), [("a", True), ("zz", False)])
def test_a_symbol_cell_takes_the_id_intern_string_returns(adapter, text, joins):
    """I/O ABI 3: the id goes into the cell unchanged (#2516 in wirelog).

    The program holds a single symbol, so "a" is id 0: under ABI 2's id
    plus one it would neither be 0 nor join with `t("a")`. The "zz" case
    guards against PyreWire subtracting one itself.
    """
    ids: list[int] = []

    def read(ctx: IOContext) -> Any:
        ids.append(ctx.intern_string(text))
        return [[ids[-1]]]

    adapter(read)
    src = (
        f'.decl s(a: symbol)\n.input s(io="{SCHEME}", filename="x")\n'
        '.decl t(a: symbol)\nt("a").\n.decl o(a: symbol)\no(X) :- s(X), t(X).\n'
    )
    rows = _load(src)
    if joins:
        assert ids[0] == 0
        # `relation()` decodes symbol columns back to text by default (#257).
        assert rows == [("a",)]
    else:
        assert rows == []


def test_intern_string_raises_when_wirelog_returns_minus_one(monkeypatch):
    """#260: negative return from wirelog_io_ctx_intern_string raises WirelogInternError."""
    monkeypatch.setattr(io_adapter_mod.LIB, "wirelog_io_ctx_intern_string", lambda _ctx, _b: -1)
    ctx = IOContext(io_adapter_mod.IOCtxHandle(1))
    with pytest.raises(WirelogInternError, match="rc=-1"):
        ctx.intern_string("a")


def test_intern_string_accepts_zero(monkeypatch):
    """#260: 0 is the first valid symbol id under I/O ABI 3."""
    monkeypatch.setattr(io_adapter_mod.LIB, "wirelog_io_ctx_intern_string", lambda _ctx, _b: 0)
    ctx = IOContext(io_adapter_mod.IOCtxHandle(1))
    assert ctx.intern_string("a") == 0


def test_intern_string_failure_in_adapter_raises_io_error_with_cause(adapter, monkeypatch):
    """#260: failed intern_string in read() wraps WirelogInternError in WirelogIOError."""
    monkeypatch.setattr(io_adapter_mod.LIB, "wirelog_io_ctx_intern_string", lambda _ctx, _b: -1)

    def read(ctx: IOContext) -> Any:
        return [[ctx.intern_string("a")]]

    adapter(read)
    src = (
        f'.decl s(a: symbol)\n.input s(io="{SCHEME}", filename="x")\n'
        ".decl o(a: symbol)\no(X) :- s(X).\n"
    )
    with BatchProgram.from_string(src) as program:
        with pytest.raises(WirelogIOError) as exc_info:
            program.evaluate()
        assert isinstance(exc_info.value.__cause__, WirelogInternError)


def test_rows_have_the_physical_width_of_an_inline_compound(adapter):
    widths = []

    def read(ctx: IOContext) -> Any:
        widths.append(ctx.num_cols)
        return [[1, 10, 20, 4]]

    adapter(read)
    src = (
        f'.decl n(id: int64, p: pair/2 inline, s: int64)\n.input n(io="{SCHEME}", filename="x")\n'
        ".decl o(a: int64, b: int64)\no(B, S) :- n(I, pair(A, B), S).\n"
    )
    assert _load(src) == [(20, 4)]
    assert widths == [4]


@pytest.fixture
def allocated(monkeypatch) -> list[int]:
    """Addresses the read callback allocated."""
    addresses: list[int] = []
    malloc = io_adapter_mod.libc_malloc

    def record_malloc(size: int) -> int:
        address = malloc(size)
        addresses.append(address)
        return address

    monkeypatch.setattr(io_adapter_mod, "libc_malloc", record_malloc)
    return addresses


@pytest.mark.parametrize("read", REFUSED.values(), ids=REFUSED.keys())
def test_a_refused_read_allocates_no_buffer(adapter, allocated, read):
    """wirelog frees only a buffer it was given, so this one would leak."""
    adapter(read)
    with BatchProgram.from_string(SRC) as program, pytest.raises(WirelogIOError):
        program.evaluate()
    assert allocated == []


def test_an_accepted_read_allocates_one_buffer(adapter, allocated):
    adapter(lambda _ctx: [[1], [2]])
    assert sorted(_load()) == [(1,), (2,)]
    assert len(allocated) == 1


# --- reporting why a load failed -------------------------------------------


def _failed_load(src: str = SRC, method: str = "evaluate") -> WirelogIOError:
    with BatchProgram.from_string(src) as program:
        with pytest.raises(WirelogIOError) as info:
            getattr(program, method)()
    return info.value


@pytest.mark.parametrize("method", ["evaluate", "load_input_files", "load_all_facts"])
def test_the_error_carries_what_read_raised(adapter, method):
    cause = RuntimeError("database is down")

    def read(_ctx: IOContext) -> Any:
        raise cause

    adapter(read)
    error = _failed_load(method=method)
    assert str(error) == (
        f"I/O adapter {SCHEME!r} failed to read relation 'n': RuntimeError: database is down"
    )
    assert error.__cause__ is cause


@pytest.mark.parametrize(
    "rows, where, origin",
    [
        ([[1], [None]], "row 1, column 0: ", TypeError),
        ([[1], [2**63]], "row 1, column 0: ", ValueError),
        ([[1], 5], "row 1: ", TypeError),
        ([[1], [2, 3]], "row 1: has 2 cols, expected 1", type(None)),
    ],
)
def test_the_error_locates_a_bad_row(adapter, rows, where, origin):
    adapter(lambda _ctx: rows)
    error = _failed_load()
    assert f"relation 'n': ValueError: {where}" in str(error)
    assert isinstance(error.__cause__, ValueError)
    assert isinstance(error.__cause__.__cause__, origin)


def test_a_validate_failure_is_reported():
    cause = ValueError("no such table")

    @register_adapter(SCHEME)
    class _Adapter:
        def read(self, ctx: IOContext) -> Any:
            return []

        def validate(self, ctx: IOContext) -> None:
            raise cause

    try:
        error = _failed_load()
    finally:
        unregister_adapter(SCHEME)
    assert str(error) == (
        f"I/O adapter {SCHEME!r} failed to validate relation 'n': ValueError: no such table"
    )
    assert error.__cause__ is cause


def test_a_failure_on_the_second_read_is_reported(adapter):
    """`load_input_files()` reads once to create the executor, then again."""
    reads = []

    def read(_ctx: IOContext) -> Any:
        reads.append(1)
        if len(reads) == 2:
            raise RuntimeError("gone")
        return [[1]]

    adapter(read)
    with BatchProgram.from_string(SRC) as program:
        with pytest.raises(WirelogIOError, match="RuntimeError: gone"):
            program.load_input_files()
        with pytest.raises(WirelogError):  # the program does not recover
            program.evaluate()


MISSING_CSV = '.decl m(a: int64)\n.input m(filename="/nonexistent/pyrewire.csv")\n'


def test_a_nested_failure_stays_with_the_nested_load(adapter):
    def inner(_ctx: IOContext) -> Any:
        raise RuntimeError("inner")

    @register_adapter("pytest_read_inner")
    class _Inner:
        read = staticmethod(inner)

    nested = []

    def read(_ctx: IOContext) -> Any:
        nested.append(str(_failed_load(SRC.replace(SCHEME, "pytest_read_inner"))))
        return [[1]]

    adapter(read)
    try:
        assert _load() == [(1,)]
        with BatchProgram.from_string(SRC + MISSING_CSV) as program:
            with pytest.raises(WirelogError) as info:
                program.evaluate()
    finally:
        unregister_adapter("pytest_read_inner")
    assert len(nested) == 2 and all("RuntimeError: inner" in text for text in nested)
    assert info.value.__cause__ is None


def test_a_failure_is_not_reported_for_a_later_load(adapter):
    adapter(_raises)
    _failed_load()
    with BatchProgram.from_string(MISSING_CSV) as program:
        with pytest.raises(WirelogError) as info:
            program.evaluate()
    assert info.value.__cause__ is None


def test_concurrent_loads_report_their_own_failure(adapter):
    barrier = threading.Barrier(2)

    def read(_ctx: IOContext) -> Any:
        barrier.wait(timeout=30)
        raise RuntimeError(threading.current_thread().name)

    adapter(read)
    errors: dict[str, BaseException] = {}

    def load() -> None:
        try:
            with BatchProgram.from_string(SRC) as program:
                program.evaluate()
        except BaseException as exc:
            errors[threading.current_thread().name] = exc

    threads = [threading.Thread(target=load, name=name) for name in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert {name: str(exc.__cause__) for name, exc in errors.items()} == {
        "one": "one",
        "two": "two",
    }


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), SystemExit(3)])
def test_requests_to_stop_pass_through(adapter, exc):
    def read(_ctx: IOContext) -> Any:
        raise exc

    adapter(read)
    with BatchProgram.from_string(SRC) as program:
        with pytest.raises(type(exc)) as info:
            program.evaluate()
    assert info.value is exc


class _CustomBase(BaseException):
    pass


@pytest.mark.parametrize("exc", [_CustomBase("x"), asyncio.CancelledError()])
def test_other_base_exceptions_are_wrapped(adapter, exc):
    def read(_ctx: IOContext) -> Any:
        raise exc

    adapter(read)
    assert _failed_load().__cause__ is exc


class _Unprintable(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no text")


class _BadCell:
    def __int__(self) -> int:
        raise _Unprintable


def test_an_exception_without_text_is_reported_by_type(adapter):
    def read(_ctx: IOContext) -> Any:
        raise _Unprintable

    adapter(read)
    assert str(_failed_load()).endswith("relation 'n': _Unprintable")
    unregister_adapter(SCHEME)
    adapter(lambda _ctx: [[_BadCell()]])
    assert str(_failed_load()).endswith("ValueError: row 0, column 0: _Unprintable")


def test_the_async_proxy_reports_the_cause(adapter):
    adapter(_raises)

    async def run() -> None:
        async with AsyncBatchProgram(SRC) as program:
            with pytest.raises(WirelogIOError, match="database is down") as info:
                await program.evaluate()
            assert isinstance(info.value.__cause__, RuntimeError)

    asyncio.run(run())


def test_a_handled_failure_releases_the_frame_of_read(adapter):
    class Resource:
        pass

    refs = []

    def read(_ctx: IOContext) -> Any:
        resource = Resource()
        refs.append(weakref.ref(resource))
        raise RuntimeError("down")

    adapter(read)
    enabled = gc.isenabled()
    gc.disable()
    try:
        with BatchProgram.from_string(SRC) as program:
            # Not `pytest.raises`, which keeps the traceback.
            try:
                program.evaluate()
            except WirelogIOError:
                pass
        assert len(refs) == 1
        assert refs[0]() is None
    finally:
        if enabled:
            gc.enable()


def test_a_context_kept_from_validate_is_refused():
    """It once described the relation in `read()`. Empty answers would load
    the wrong rows."""

    @register_adapter("pytest_read_kept")
    class _Keeps:
        def validate(self, ctx: IOContext) -> None:
            self.ctx = ctx

        def read(self, ctx: IOContext) -> Any:
            limit = self.ctx.param("limit")
            return [[1], [2], [3]][: int(limit) if limit else None]

    try:
        error = _failed_load(SRC.replace(SCHEME, "pytest_read_kept"))
    finally:
        unregister_adapter("pytest_read_kept")
    assert "RuntimeError: IOContext used after the callback that received it" in str(error)


def test_no_accessor_answers_after_the_callback(adapter):
    kept: list[IOContext] = []

    def read(ctx: IOContext) -> Any:
        kept.append(ctx)
        return [[1]]

    adapter(read)
    assert _load() == [(1,)]
    uses: list[Callable[[IOContext], object]] = [
        lambda ctx: ctx.relation_name,
        lambda ctx: ctx.num_cols,
        lambda ctx: ctx.col_type(0),
        lambda ctx: ctx.param("filename"),
        lambda ctx: ctx.intern_string("a"),
    ]
    for use in uses:
        with pytest.raises(RuntimeError, match="after the callback"):
            use(kept[0])


def test_a_stop_raised_while_an_exception_is_formatted_is_raised():
    class Stops(Exception):
        def __str__(self) -> str:
            raise SystemExit

    @register_adapter(SCHEME)
    class _Adapter:
        def read(self, ctx: IOContext) -> Any:
            return []

        def validate(self, ctx: IOContext) -> None:
            raise Stops

    try:
        with BatchProgram.from_string(SRC) as program:
            with pytest.raises(SystemExit):
                program.evaluate()
    finally:
        unregister_adapter(SCHEME)


LATE_CONTEXT = f"""
import traceback
from pyrewire import BatchProgram, WirelogIOError
from pyrewire.io_adapter import register_adapter

class Late(Exception):
    def __init__(self, ctx):
        self.ctx = ctx
    def __str__(self):
        return f"<{{self.ctx.relation_name}}|{{self.ctx.num_cols}}|{{self.ctx.param('filename')}}>"

@register_adapter({SCHEME!r})
class A:
    def read(self, ctx):
        raise Late(ctx)

with BatchProgram.from_string({SRC!r}) as program:
    try:
        program.evaluate()
    except WirelogIOError as exc:
        assert "Late: <n|1|x>" in str(exc), str(exc)
        traceback.format_exception(exc)
        print("survived")
"""


def test_an_exception_may_outlive_the_context_it_keeps():
    """wirelog frees the context after the call; reading it later crashed.

    In a subprocess, because a failure is a segmentation fault.
    """
    done = subprocess.run(
        [sys.executable, "-c", LATE_CONTEXT], capture_output=True, text=True, timeout=120
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "survived"
