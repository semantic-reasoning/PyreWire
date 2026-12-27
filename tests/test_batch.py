# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `pyrewire.batch.BatchProgram` and `Result` (#17 + #18)."""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any

import pytest

from pyrewire._core.errors import ExecError, InvalidIRError
from pyrewire._ffi import LIB
from pyrewire.batch import BatchProgram, Result

# ----------------------------------------------------------------------
# BatchProgram (#17)
# ----------------------------------------------------------------------


def test_from_string_optimize_evaluate():
    src = """
    .decl edge(x: int32, y: int32)
    .decl reach(x: int32)
    edge(1, 2).
    edge(2, 3).
    reach(X) :- edge(X, _).
    """
    with BatchProgram.from_string(src) as bp:
        bp.optimize()
        res = bp.evaluate()
        try:
            assert isinstance(res, Result)
        finally:
            res.close()


def test_from_file_parses(tmp_path: Path):
    p = tmp_path / "tiny.dl"
    p.write_text(".decl edge(x: int32, y: int32)\n" "edge(1, 2).\n" "edge(2, 3).\n")
    with BatchProgram.from_file(p) as bp:
        bp.optimize()
        bp.evaluate().close()


def test_close_is_idempotent():
    bp = BatchProgram.from_string(".decl x(a: int32)\n")
    bp.close()
    bp.close()  # second call must be a no-op


def test_call_after_close_raises():
    bp = BatchProgram.from_string(".decl x(a: int32)\n")
    bp.close()
    with pytest.raises(ExecError):
        bp.optimize()


def test_evaluate_without_optimize_is_allowed():
    """`optimize()` is optional — `evaluate` still produces a result."""
    with BatchProgram.from_string(".decl x(a: int32)\nx(1).\n") as bp:
        res = bp.evaluate()
        res.close()


# A rule with four or more body atoms lets SIP insert a semijoin with
# something resolved above it. Before wirelog#955 the semijoin widened the
# reported output layout by the right relation's arity, shifting every
# column resolved above it; the out-of-range lookup then fell back to
# column 0, so the last head variable silently came back as 0 (#180).
#
# The corruption is silent — `evaluate()` succeeds and returns the right
# row count and arity — so this compares the optimized result against the
# unoptimized one instead of just asserting evaluation worked.
_SEMIJOIN_LAYOUT_SRC = """
.decl typ(s: int32, c: int32)
.decl mand(c: int32)
.decl ord(s: int32, o: int32)
.decl rsn(s: int32, r: int32)
.decl out(o: int32, s: int32, r: int32)

out(O, S, R) :- mand(C), typ(S, C), ord(S, O), rsn(S, R).

typ(1, 5).
mand(5).
ord(1, 10).
rsn(1, 7).
"""


def _semijoin_layout_rows(optimize: bool) -> list[tuple[int, ...]]:
    with BatchProgram.from_string(_SEMIJOIN_LAYOUT_SRC) as bp:
        if optimize:
            bp.optimize()
        bp.load_all_facts()
        res = bp.evaluate()
        try:
            return sorted({tuple(int(v) for v in row) for row in res.relation("out")})
        finally:
            res.close()


def test_optimize_preserves_head_bindings_with_four_body_atoms():
    """`optimize()` must not change the answer (#180, wirelog#955)."""
    optimized = _semijoin_layout_rows(optimize=True)

    assert optimized == _semijoin_layout_rows(optimize=False)
    assert optimized == [(10, 1, 7)]


_RECURSIVE_AGG_IN_SCC = """
.decl Edge(a: int32, b: int32)
.decl Label(x: int32, l: int32)
.decl Big(x: int32)
Edge(1,2). Edge(2,3). Edge(3,4).
Label(x, min(x)) :- Edge(x, y).
Label(y, min(y)) :- Edge(x, y).
Label(x, min(l)) :- Label(y, l), Edge(y, x).
Big(x)           :- Label(x, l), l > 2.
Label(x, min(9)) :- Big(x).
"""


def test_recursive_aggregate_sharing_an_scc_is_refused():
    """A recursive `min()`/`max()` in an SCC with another relation is
    refused at plan generation from wirelog 0.60.0 on (wirelog#1021).

    Through 0.54.0 this program returned `Label` all-1 while still
    reporting `Big(3)` and `Big(4)` -- two nodes said to carry a label
    above 2 when no surviving label exceeds 1. The refusal reaches
    PyreWire as `InvalidIRError` from `evaluate()`; `optimize()` still
    succeeds, because the rejection happens in plan generation.
    """
    with BatchProgram.from_string(_RECURSIVE_AGG_IN_SCC) as bp:
        bp.optimize()
        with pytest.raises(InvalidIRError):
            bp.evaluate()


# ----------------------------------------------------------------------
# Result (#18)
# ----------------------------------------------------------------------


def _build_reach_result() -> tuple[BatchProgram, Result]:
    src = """
    .decl edge(x: int32, y: int32)
    .decl reach(x: int32)
    edge(1, 2).
    edge(2, 3).
    reach(X) :- edge(X, _).
    """
    bp = BatchProgram.from_string(src)
    bp.optimize()
    return bp, bp.evaluate()


def test_cardinality_returns_int():
    bp, res = _build_reach_result()
    try:
        n = res.cardinality("reach")
        assert isinstance(n, int)
        assert n >= 0
    finally:
        res.close()
        bp.close()


def test_relation_decodes_ints():
    bp, res = _build_reach_result()
    try:
        # `reach` is derived (IDB) — batch result exposes IDB rows.
        rows = res.relation("reach")
        assert rows  # rule produces facts
        assert all(isinstance(c, int) for r in rows for c in r)
    finally:
        res.close()
        bp.close()


def test_write_csv_roundtrip(tmp_path: Path):
    bp, res = _build_reach_result()
    try:
        out = tmp_path / "reach.csv"
        res.write_csv("reach", out)
        rows = list(csv.reader(out.open()))
        assert res.cardinality("reach") == len(rows)
    finally:
        res.close()
        bp.close()


_SYMBOL_SRC = """
.decl s(a: symbol, n: int64)
s("x", 1).
s("y", 2).
.decl t(a: symbol, n: int64)
t(X, N) :- s(X, N).
"""


def test_symbol_columns_decode_by_default_and_can_return_ids(tmp_path: Path):
    """#257: `symbol` columns decode to text by default; `decode_symbols=False` returns raw ids."""
    # wirelog numbers a program's symbols from 0 in order of first appearance.
    with BatchProgram.from_string(_SYMBOL_SRC) as bp:
        res = bp.evaluate()
        try:
            assert sorted(res.relation("t")) == [("x", 1), ("y", 2)]
            assert sorted(res.relation_iter("t")) == [("x", 1), ("y", 2)]
            assert sorted(res.relation("t", decode_symbols=False)) == [("0", 1), ("1", 2)]
            assert sorted(res.relation_iter("t", decode_symbols=False)) == [("0", 1), ("1", 2)]
            out = tmp_path / "t.csv"
            res.write_csv("t", out)
            with out.open(newline="") as fh:
                assert sorted(csv.reader(fh)) == [["0", "1"], ["1", "2"]]
        finally:
            res.close()


def test_relation_iter_matches_relation():
    bp, res = _build_reach_result()
    try:
        a = res.relation("reach")
        b = list(res.relation_iter("reach"))
        assert a == b
    finally:
        res.close()
        bp.close()


def test_write_csv_unexported_relation_raises(tmp_path: Path):
    """EDB-only relations are not in the batch result; `write_csv` must
    surface the underlying ExecError rather than silently writing nothing."""
    bp, res = _build_reach_result()
    try:
        with pytest.raises(ExecError):
            res.write_csv("edge", tmp_path / "edge.csv")
    finally:
        res.close()
        bp.close()


def test_close_after_program_close_ok():
    bp, res = _build_reach_result()
    res.close()
    bp.close()  # closing program AFTER result must not raise


def test_call_after_result_close_raises():
    bp, res = _build_reach_result()
    res.close()
    with pytest.raises(ExecError):
        res.cardinality("edge")
    bp.close()


# A result borrows wirelog's program, so `relation()` still converts columns
# after the program is closed (#245).
_TYPED_SRC = """
.decl e(x: int64, y: float)
e(1, 2.5).
.decl p(x: int64, y: float)
p(X, Y) :- e(X, Y).
"""


def _assert_typed(rows: list[tuple[Any, ...]]) -> None:
    assert rows == [(1, 2.5)]
    assert [type(v) for v in rows[0]] == [int, float]


def test_relation_converts_after_the_with_block_closes_the_program():
    """The example from #245: nothing is looked up before the block ends."""
    with BatchProgram.from_string(_TYPED_SRC) as bp:
        res = bp.evaluate()
    try:
        _assert_typed(res.relation("p"))
        _assert_typed(list(res.relation_iter("p")))
    finally:
        res.close()


def test_relation_converts_after_a_temporary_batch_program_is_collected():
    """`__del__` of the unnamed `BatchProgram` closes it before `relation()`."""
    res = BatchProgram.from_string(_TYPED_SRC).evaluate()
    try:
        _assert_typed(res.relation("p"))
    finally:
        res.close()


def test_relation_converts_after_only_the_program_is_closed():
    bp = BatchProgram.from_string(_TYPED_SRC)
    res = bp.evaluate()
    try:
        before = res.relation("p")
        bp.program.close()
        _assert_typed(before)
        assert res.relation("p") == before
    finally:
        res.close()
        bp.close()


def test_relation_after_close_still_rejects_an_undeclared_relation():
    with BatchProgram.from_string(_TYPED_SRC) as bp:
        res = bp.evaluate()
    try:
        with pytest.raises(ExecError):
            res.relation("nope")
    finally:
        res.close()


@pytest.mark.parametrize("result_first", [False, True])
def test_the_program_is_freed_after_its_result(monkeypatch, result_first):
    frees: list[str] = []
    for name in ("wirelog_result_free", "wirelog_executor_free", "wirelog_program_free"):
        real = getattr(LIB, name)

        def record(handle: Any, real: Any = real, name: str = name) -> None:
            if handle.value:
                frees.append(name)
            real(handle)

        monkeypatch.setattr(LIB, name, record)
    bp = BatchProgram.from_string(_TYPED_SRC)
    res = bp.evaluate()
    owner = bp.program._owned
    first, second = (res, bp) if result_first else (bp, res)
    first.close()
    second.close()
    assert frees[-1] == "wirelog_program_free"
    assert sorted(frees) == sorted(
        ["wirelog_result_free", "wirelog_executor_free", "wirelog_program_free"]
    )
    assert owner.value is None and owner._users == 0


def test_relation_raises_when_the_program_closed_before_the_result_borrowed_it(monkeypatch):
    """Another thread may close the program while `evaluate()` runs."""
    bp = BatchProgram.from_string(_TYPED_SRC)
    real = LIB.wirelog_evaluate

    def evaluate_then_close(*args: Any) -> Any:
        handle = real(*args)
        bp.program.close()
        return handle

    monkeypatch.setattr(LIB, "wirelog_evaluate", evaluate_then_close)
    res = bp.evaluate()
    try:
        with pytest.raises(ExecError, match="Program is closed"):
            res.relation("p")
        assert res.cardinality("p") == 1  # the result itself is still usable
    finally:
        res.close()
        owner = bp.program._owned
        bp.close()
    assert owner.value is None and owner._users == 0


def test_cardinality_is_zero_for_unknown_relation():
    """An unknown relation has cardinality 0."""
    with BatchProgram.from_string(".decl x(a: int32)\n") as bp:
        res = bp.evaluate()
        try:
            assert res.cardinality("does_not_exist") == 0
        finally:
            res.close()


# ----------------------------------------------------------------------
# Empty derived relations (#227, wirelog#2514 fixed in wirelog 0.74.0)
# ----------------------------------------------------------------------

EMPTY_SRC = """
.decl n(a: int64)
n(1).
.decl o(a: int64)
o(X) :- n(X), X > 5.
.decl p(a: int64)
p(X) :- o(X).
u(X) :- n(X), X > 5.
"""

# `o` has no rows, `p` derives only from the empty `o`, and `u` is a rule
# head without a `.decl`.
EMPTY_DERIVED = ["o", "p", "u"]


def _empty_result(optimize: bool) -> Result:
    program = BatchProgram.from_string(EMPTY_SRC)
    if optimize:
        program.optimize()
    result = program.evaluate()
    program.close()  # the result keeps what it needs (#245)
    return result


@pytest.mark.parametrize("optimize", [False, True])
@pytest.mark.parametrize("name", EMPTY_DERIVED)
def test_an_empty_derived_relation_has_no_rows(optimize: bool, name: str, tmp_path: Path):
    with _empty_result(optimize) as result:
        assert result.cardinality(name) == 0
        assert result.relation(name) == []
        assert list(result.relation_iter(name)) == []
        out = tmp_path / f"{name}.csv"
        result.write_csv(name, out)
        assert out.read_bytes() == b""


@pytest.mark.parametrize("optimize", [False, True])
@pytest.mark.parametrize("name", ["n", "typo"])
def test_a_relation_the_result_has_no_entry_for_still_raises(
    optimize: bool, name: str, tmp_path: Path
):
    """An input relation that heads no rule, and an undeclared name."""
    with _empty_result(optimize) as result:
        assert result.cardinality(name) == 0
        with pytest.raises(ExecError):
            result.relation(name)
        with pytest.raises(ExecError):
            list(result.relation_iter(name))
        with pytest.raises(ExecError):
            result.write_csv(name, tmp_path / f"{name}.csv")


_INLINE_COMPOUND_SRC = """
.decl m(a: int64, p: pair/2 inline, z: int64)
m(1, 10, 20, 4).
.decl q(a: int64, p: pair/2 inline, z: int64)
q(A, X, Y, Z) :- m(A, X, Y, Z).
.decl n(a: int64, c: pair(symbol, float) inline, z: symbol)
n(1, "zz", 2.5, "t").
.decl o(a: int64, c: pair(symbol, float) inline, z: symbol)
o(A, S, F, Z) :- n(A, S, F, Z).
"""


def test_relation_aligns_columns_after_inline_compound():
    """#258: inline compounds consume `compound_arity` cells without shifting later columns."""
    with BatchProgram.from_string(_INLINE_COMPOUND_SRC) as bp:
        res = bp.evaluate()
        try:
            assert res.relation("q") == [(1, (10, 20), 4)]
            assert list(res.relation_iter("q")) == [(1, (10, 20), 4)]
            assert res.relation("o") == [(1, (1, 2.5), "t")]
            assert list(res.relation_iter("o")) == [(1, (1, 2.5), "t")]
            assert res.relation("o", decode_symbols=False) == [(1, (1, 2.5), "2")]
        finally:
            res.close()


@pytest.mark.parametrize("csv_row", ["1,2,3\n", "1,2,3,4,5\n", "\n"])
def test_read_csv_rejects_row_width_mismatch(tmp_path: Path, csv_row: str):
    """#258: rows whose width disagrees with the schema raise ExecError instead of truncating."""
    with BatchProgram.from_string(_INLINE_COMPOUND_SRC) as bp:
        schema = bp.program.schema("q")
        assert schema is not None
        res = bp.evaluate()
        try:
            bad = tmp_path / "bad.csv"
            bad.write_text(csv_row, encoding="utf-8")
            with pytest.raises(ExecError, match="row width mismatch"):
                list(res._read_csv(str(bad), schema))
        finally:
            res.close()


_UNDECLARED_HEAD_SRC = """
.decl f(a: int64, b: float, s: symbol)
f(1, 2.5, "zz").
u(S, A, B) :- f(A, B, S).
.decl w(x: float)
w(X + 1.0) :- f(_, X, _).
v(X) :- w(X).
empty_u(X) :- f(X, _, _), X < 0.
"""


def test_relation_returns_raw_cells_for_undeclared_rule_head():
    """#259: a rule head without .decl has a 0-column schema and returns raw CSV cells."""
    with BatchProgram.from_string(_UNDECLARED_HEAD_SRC) as bp:
        res = bp.evaluate()
        try:
            assert res.cardinality("u") == 1
            assert res.relation("u") == [("0", "1", "2.5")]
            assert res.relation("u", decode_symbols=False) == [("0", "1", "2.5")]
            assert list(res.relation_iter("u")) == [("0", "1", "2.5")]
            assert list(res.relation_iter("u", decode_symbols=False)) == [("0", "1", "2.5")]
            assert res.cardinality("v") == 1
            assert res.relation("v") == [("3.5",)]
            assert list(res.relation_iter("v")) == [("3.5",)]
            assert res.cardinality("empty_u") == 0
            assert res.relation("empty_u") == []
            assert list(res.relation_iter("empty_u")) == []
        finally:
            res.close()


_NULLARY_HEAD_SRC = """
.decl f(a: int64)
f(1).
.decl p()
p() :- f(_).
q() :- f(_).
.decl empty_p()
empty_p() :- f(X), X < 0.
empty_q() :- f(X), X < 0.
.decl r(a: int64)
r(X) :- f(X).
"""


@pytest.mark.parametrize("optimize", [False, True], ids=["plain", "optimized"])
def test_relation_returns_nullary_tuple_for_zero_arity_heads(optimize: bool):
    """#259, #274: 0-arity relations with a tuple return [()] (declared and undeclared)."""
    with BatchProgram.from_string(_NULLARY_HEAD_SRC) as bp:
        if optimize:
            bp.optimize()
        res = bp.evaluate()
        try:
            for name in ("p", "q"):
                assert res.cardinality(name) == 1
                assert res.relation(name) == [()]
                assert list(res.relation_iter(name)) == [()]
            for name in ("empty_p", "empty_q"):
                assert res.cardinality(name) == 0
                assert res.relation(name) == []
                assert list(res.relation_iter(name)) == []
            assert res.relation("r") == [(1,)]
        finally:
            res.close()
