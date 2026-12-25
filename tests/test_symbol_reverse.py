# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for wirelog 0.74.0 symbol reverse lookup (#257)."""

from __future__ import annotations

import asyncio

import pytest

from pyrewire import (
    AsyncEasySession,
    AsyncSession,
    BatchProgram,
    EasySession,
    ExecError,
    Program,
    Session,
    WirelogVersionError,
)
from pyrewire._core.lanes import INT64_MAX, INT64_MIN
from pyrewire._ffi import LIB
from pyrewire._ffi._types import OnDeltaFn

_PROG_ONLY_SRC = """
.decl seed(s: symbol)
seed("only_in_prog").
seed("").
.decl derived(s: symbol)
derived(S) :- seed(S).
"""

_RULE_GENERATED_SRC = """
.decl edge(a: symbol, b: symbol)
.decl out(s: symbol)
out(S) :- edge(A, _), S = cat(A, "_derived").
"""


def test_program_symbol_text_decodes_and_distinguishes_empty_and_missing():
    with Program.from_string(_PROG_ONLY_SRC) as prog:
        rows = prog.facts_raw("seed")
        id_by_idx = [row[0] for row in rows]
        decoded = {prog.symbol_text(sid) for sid in id_by_idx}
        assert decoded == {"only_in_prog", ""}
        assert prog.symbol_text(-1) is None
        assert prog.symbol_text(999999) is None


def test_program_symbol_text_validation_and_closed_and_version(monkeypatch):
    with Program.from_string(_PROG_ONLY_SRC) as prog:
        with pytest.raises(TypeError):
            prog.symbol_text(True)  # type: ignore[arg-type]
        with pytest.raises(TypeError):
            prog.symbol_text("0")  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            prog.symbol_text(INT64_MAX + 1)
        with pytest.raises(ValueError):
            prog.symbol_text(INT64_MIN - 1)

        monkeypatch.setattr("pyrewire.program.has_intern_reverse_api", lambda: False)
        with pytest.raises(WirelogVersionError, match="0.74.0"):
            prog.symbol_text(0)

    with pytest.raises(ExecError, match="Program is closed"):
        prog.symbol_text(0)


def test_result_symbol_text_and_relation_after_batch_close():
    with BatchProgram.from_string(_PROG_ONLY_SRC) as bp:
        res = bp.evaluate()
    try:
        # Works after BatchProgram (and its Program) is closed.
        assert sorted(res.relation("derived")) == [("",), ("only_in_prog",)]
        assert sorted(res.relation_iter("derived")) == [("",), ("only_in_prog",)]
        raw_ids = [int(row[0]) for row in res.relation("derived", decode_symbols=False)]
        assert {res.symbol_text(sid) for sid in raw_ids} == {"", "only_in_prog"}
        assert res.symbol_text(-1) is None
        assert res.symbol_text(999999) is None
    finally:
        res.close()
    with pytest.raises(ExecError, match="Result is closed"):
        res.symbol_text(0)


def test_easy_session_decodes_program_only_and_rule_symbols():
    with EasySession(_PROG_ONLY_SRC) as s:
        assert sorted(s.preview_inline_facts("seed")) == [("",), ("only_in_prog",)]
        assert sorted(s.snapshot("derived")) == [("",), ("only_in_prog",)]
        assert s.symbol_text(-1) is None
        assert s.symbol_text(999999) is None

    with EasySession(_RULE_GENERATED_SRC) as s:
        s.insert("edge", ["alpha", "beta"])
        deltas = s.step()
        out_rows = [row for rel, row, diff in deltas if rel == "out" and diff > 0]
        assert out_rows == [("alpha_derived",)]
        derived_id = s.lookup_symbol("alpha_derived")
        assert derived_id is not None
        text = s.symbol_text(derived_id)
        assert text == "alpha_derived"

    # Returned str must be owned by Python and survive session close.
    assert text == "alpha_derived"
    with pytest.raises(ExecError, match="session is closed"):
        s.symbol_text(0)


def test_easy_session_symbol_text_inside_delta_and_source_visit_callbacks():
    delta_seen: list[str | None] = []
    with EasySession(_RULE_GENERATED_SRC) as s:

        def on_delta(ev: tuple[str, tuple[object, ...], int]) -> None:
            rel, row, _diff = ev
            if rel == "out":
                sid = s.lookup_symbol(str(row[0]))
                delta_seen.append(s.symbol_text(sid) if sid is not None else None)

        s.set_delta_callback(on_delta)
        s.insert("edge", ["k", "v"])
        s.step()
        assert delta_seen == ["k_derived"]

    visit_seen: list[str | None] = []
    with EasySession(".decl r(a: symbol)\n") as s:
        sid_empty = s.intern("")
        sid_hi = s.intern("hi")
        s.insert("r", ["hi"])
        s.insert("r", [""])

        def visit(row: tuple[object, ...]) -> None:
            # symbol_text is lock-free and safe inside source_visit (no BusyError).
            visit_seen.append(s.symbol_text(sid_hi))
            visit_seen.append(s.symbol_text(sid_empty))
            visit_seen.append(s.symbol_text(999999))

        s.source_visit("r", visit, max_rows=10)
        assert visit_seen[:3] == ["hi", "", None]


def test_session_symbol_text_decodes_program_only_and_callbacks():
    with Program.from_string(_PROG_ONLY_SRC) as prog:
        with Session(prog) as s:
            assert sorted(s.preview_inline_facts("seed")) == [("",), ("only_in_prog",)]
            sid = s.lookup_symbol("only_in_prog")
            assert sid is not None
            text = s.symbol_text(sid)
            assert text == "only_in_prog"
            assert s.symbol_text(-1) is None
            assert s.symbol_text(999999) is None

            deltas = s.step()
            derived_ids = [row[0] for rel, row, diff in deltas if rel == "derived" and diff > 0]
            assert sorted(s.symbol_text(i) or "" for i in derived_ids) == ["", "only_in_prog"]

            # Also verify calling symbol_text from inside a C delta callback.
            delta_seen: list[str | None] = []

            with Program.from_string(_PROG_ONLY_SRC) as p_cb, Session(p_cb) as s_cb:

                @OnDeltaFn  # type: ignore[untyped-decorator]
                def c_delta_cb(
                    rel_b: bytes, row_p: object, ncols: int, diff: int, _ud: object
                ) -> None:
                    if rel_b == b"derived" and diff > 0 and ncols >= 1:
                        delta_seen.append(s_cb.symbol_text(int(row_p[0])))  # type: ignore[index]

                assert LIB.wirelog_session_set_delta_cb(s_cb._handle, c_delta_cb, None) == 0
                assert LIB.wirelog_session_step(s_cb._handle) == 0
                assert sorted(x for x in delta_seen if x is not None) == ["", "only_in_prog"]

        with pytest.raises(ExecError, match="session is closed"):
            s.symbol_text(sid)

    # Returned str survives both Session and Program close.
    assert text == "only_in_prog"

    with Program.from_string('.decl e(a: symbol)\n.decl keep(a: symbol)\nkeep("p").\n') as p2:
        p_id = p2.facts_raw("keep")[0][0]
        with Session(p2) as s2:
            s2.insert("e", [[p_id], [999999]])
            visit_seen: list[str | None] = []

            def visit(row: tuple[object, ...]) -> None:
                visit_seen.append(s2.symbol_text(p_id))
                visit_seen.append(s2.symbol_text(999999))

            rows = s2.source_rows("e", max_rows=10)
            assert set(rows) == {("p",), (999999,)}
            s2.source_visit("e", visit, max_rows=10)
            assert visit_seen[:2] == ["p", None]


def test_session_symbol_text_validation_and_version_guard(monkeypatch):
    with Program.from_string(_PROG_ONLY_SRC) as prog:
        with Session(prog) as s:
            with pytest.raises(TypeError):
                s.symbol_text(False)  # type: ignore[arg-type]
            with pytest.raises(ValueError):
                s.symbol_text(INT64_MAX + 1)

            monkeypatch.setattr("pyrewire.session.has_symbol_text_api", lambda: False)
            with pytest.raises(WirelogVersionError, match="0.74.0"):
                s.symbol_text(0)


def test_async_sessions_symbol_text():
    async def run() -> None:
        async with AsyncEasySession(_PROG_ONLY_SRC) as es:
            sid = await es.lookup_symbol("only_in_prog")
            assert sid is not None
            assert await es.symbol_text(sid) == "only_in_prog"
            assert await es.symbol_text(-1) is None

        with Program.from_string(_PROG_ONLY_SRC) as prog:
            async with AsyncSession(prog) as sess:
                sid2 = await sess.lookup_symbol("only_in_prog")
                assert sid2 is not None
                assert await sess.symbol_text(sid2) == "only_in_prog"
                assert await sess.symbol_text(999999) is None

    asyncio.run(run())
