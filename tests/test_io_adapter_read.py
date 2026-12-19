# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Adapter reads driven by a real `.input` directive (#225).

A cell the read callback could not convert used to leave the ctypes
callback as an exception, which ctypes prints and turns into 0, the
success code. wirelog then loaded an empty relation.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import Any

import pytest

import pyrewire.io_adapter as io_adapter_mod
from pyrewire import BatchProgram, WirelogIOError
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
        # `relation()` raises for an empty relation.
        return result.relation(relation) if result.cardinality(relation) else []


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
