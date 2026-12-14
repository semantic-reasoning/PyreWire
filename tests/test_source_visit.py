# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `source_visit` / `source_rows` on the session classes (#205).

A source visit reports the rows the host inserted into a relation and
has not removed -- never rows derived by rules -- without evaluating.
"""

from __future__ import annotations

import gc
import os
import subprocess
import sys
import textwrap
import threading
from collections import Counter

import pytest

import pyrewire.session as session_mod
from pyrewire import (
    ExecError,
    SourceQueryBusyError,
    SourceQueryError,
    SourceQueryStatus,
    SourceQueryUnknownRelationError,
    SourceQueryUnsupportedError,
    SourceQueryWorkLimitError,
    WirelogVersionError,
)
from pyrewire._core.callbacks import _REGISTRY
from pyrewire._ffi import LIB
from pyrewire._ffi._enums import ColumnType
from pyrewire._ffi._source import has_source_visit_api
from pyrewire.compound import CompoundArg
from pyrewire.session import EasySession, SourceVisitResult, _Mode

pytestmark = pytest.mark.skipif(
    not has_source_visit_api(),
    reason="loaded libwirelog does not export the source visit entry points",
)

EASY_SRC = """\
.decl edge(a: symbol, b: symbol)
.decl reach(a: symbol, b: symbol)
reach(X, Y) :- edge(X, Y).
reach(X, Z) :- reach(X, Y), edge(Y, Z).
.decl num(a: int64, b: int64)
.decl inl(a: int64)
inl(1).
.decl __hidden(a: int64)
"""

BIG = 1_000


@pytest.fixture
def easy():
    s = EasySession(EASY_SRC)
    yield s
    s.close()


def _collect(s, relation, max_rows=BIG):
    return Counter(s.source_rows(relation, max_rows=max_rows))


# --- contents ---------------------------------------------------------------


def test_unbuilt_session_visits_nothing(easy):
    calls = []
    result = easy.source_visit("num", calls.append, max_rows=BIG)
    assert result == SourceVisitResult(visited=0, complete=True)
    assert calls == []
    assert easy.source_rows("num", max_rows=0) == []


def test_symbols_decode_to_str(easy):
    easy.insert("edge", ["a", "b"])
    easy.insert("edge", ["b", "c"])
    assert _collect(easy, "edge") == Counter({("a", "b"): 1, ("b", "c"): 1})


def test_int_rows_round_trip(easy):
    easy.insert("num", [1, -2])
    easy.insert("num", [2**62, 0])
    assert _collect(easy, "num") == Counter({(1, -2): 1, (2**62, 0): 1})


def test_duplicate_row_is_visited_twice_and_remove_drops_one(easy):
    easy.insert("num", [7, 7])
    easy.insert("num", [7, 7])
    assert _collect(easy, "num") == Counter({(7, 7): 2})
    easy.remove("num", [7, 7])
    assert _collect(easy, "num") == Counter({(7, 7): 1})


def test_rule_head_reports_host_rows_only(easy):
    easy.insert("edge", ["a", "b"])
    easy.insert("edge", ["b", "c"])
    easy.insert("reach", ["x", "y"])
    derived = {row for rel, row, diff in easy.step() if rel == "reach" and diff > 0}
    assert ("a", "c") in derived
    assert _collect(easy, "reach") == Counter({("x", "y"): 1})


def test_visit_reads_pending_inputs_after_gc(easy):
    # Rows inserted but not yet stepped live in buffers PyreWire keeps
    # alive; the visit must neither need nor clear them.
    for i in range(5):
        easy.insert("num", [i, i])
    gc.collect()
    assert len(easy.source_rows("num", max_rows=BIG)) == 5
    assert len(easy._pending_easy_inputs) == 5


# --- stopping and limits -------------------------------------------------------


def test_returning_false_stops(easy):
    for i in range(3):
        easy.insert("num", [i, i])
    seen = []

    def first(row):
        seen.append(row)
        return False

    assert easy.source_visit("num", first, max_rows=BIG) == SourceVisitResult(1, False)
    assert len(seen) == 1


@pytest.mark.parametrize("answer", [None, True, 0, "", [], 1])
def test_only_false_stops(easy, answer):
    for i in range(3):
        easy.insert("num", [i, i])
    result = easy.source_visit("num", lambda row: answer, max_rows=BIG)
    assert result == SourceVisitResult(visited=3, complete=True)


def test_bound_equal_to_rows_completes(easy):
    for i in range(3):
        easy.insert("num", [i, i])
    assert easy.source_visit("num", lambda r: None, max_rows=3) == SourceVisitResult(3, True)


def test_work_limit_raises_after_partial_visit(easy):
    for i in range(4):
        easy.insert("num", [i, i])
    seen = []
    with pytest.raises(SourceQueryWorkLimitError) as info:
        easy.source_visit("num", seen.append, max_rows=2)
    assert info.value.visited == 2
    assert info.value.max_rows == 2
    assert info.value.status is SourceQueryStatus.WORK_LIMIT
    assert len(seen) == 2


def test_source_rows_work_limit_returns_nothing_partial(easy):
    for i in range(4):
        easy.insert("num", [i, i])
    with pytest.raises(SourceQueryWorkLimitError):
        easy.source_rows("num", max_rows=3)


def test_zero_bound(easy):
    assert easy.source_rows("num", max_rows=0) == []
    easy.insert("num", [1, 1])
    with pytest.raises(SourceQueryWorkLimitError) as info:
        easy.source_rows("num", max_rows=0)
    assert info.value.visited == 0


def test_stop_on_last_permitted_row_wins_over_limit(easy):
    for i in range(4):
        easy.insert("num", [i, i])
    result = easy.source_visit("num", lambda r: False, max_rows=1)
    assert result == SourceVisitResult(visited=1, complete=False)


# --- failure statuses ------------------------------------------------------------


def test_inline_facts_are_unsupported(easy):
    with pytest.raises(SourceQueryUnsupportedError) as info:
        easy.source_rows("inl", max_rows=BIG)
    assert info.value.relation == "inl"


def test_float_column_is_unsupported():
    # Kept out of EASY_SRC: a float relation makes the untyped step() fail.
    with EasySession(".decl fl(x: float)\n") as s:
        with pytest.raises(SourceQueryUnsupportedError):
            s.source_rows("fl", max_rows=BIG)


@pytest.mark.parametrize("name", ["nope", "__hidden"])
def test_unknown_or_reserved_relation(easy, name):
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_rows(name, max_rows=BIG)


def test_nul_in_relation_name_is_rejected_before_c(easy):
    easy.insert("num", [1, 1])
    with pytest.raises(ValueError, match="NUL"):
        easy.source_rows("num\x00x", max_rows=BIG)


def test_missing_schema_program_raises_exec_error(easy):
    easy._schema_program = None
    easy._schema_cache.clear()
    with pytest.raises(ExecError, match="schema"):
        easy.source_rows("num", max_rows=BIG)


@pytest.mark.parametrize(
    "bad,exc",
    [(-1, ValueError), (2**64, ValueError), (True, TypeError), (1.5, TypeError), ("3", TypeError)],
)
def test_bad_max_rows(easy, bad, exc):
    with pytest.raises(exc):
        easy.source_rows("num", max_rows=bad)


def test_max_rows_is_required(easy):
    with pytest.raises(TypeError):
        easy.source_rows("num")  # type: ignore[call-arg]


def test_closed_session_raises(easy):
    easy.close()
    with pytest.raises(ExecError, match="closed"):
        easy.source_rows("num", max_rows=BIG)


def test_missing_symbol_raises_version_error(easy, monkeypatch):
    monkeypatch.setattr(session_mod, "has_source_visit_api", lambda: False)
    with pytest.raises(WirelogVersionError, match="0.73.0"):
        easy.source_rows("num", max_rows=BIG)


# --- mode --------------------------------------------------------------------------


def test_visit_commits_no_mode(easy):
    easy.insert("num", [1, 1])
    easy.source_rows("num", max_rows=BIG)
    assert easy._mode is _Mode.UNSET


@pytest.mark.parametrize("mode_op", ["step", "snapshot"])
def test_visit_works_in_either_mode(easy, mode_op):
    easy.insert("edge", ["a", "b"])
    if mode_op == "step":
        easy.step()
    else:
        easy.snapshot("reach")
    assert _collect(easy, "edge") == Counter({("a", "b"): 1})


# --- callback exceptions ---------------------------------------------------------------


def test_user_exception_propagates_and_stops(easy):
    for i in range(3):
        easy.insert("num", [i, i])
    before = set(_REGISTRY)
    calls = []

    def boom(row):
        calls.append(row)
        raise ValueError("stop here")

    with pytest.raises(ValueError, match="stop here"):
        easy.source_visit("num", boom, max_rows=BIG)
    assert len(calls) == 1
    assert set(_REGISTRY) == before
    # The session is still usable.
    easy.insert("num", [9, 9])
    assert len(easy.source_rows("num", max_rows=BIG)) == 4


def test_base_exception_propagates(easy):
    class Halt(BaseException):
        pass

    easy.insert("num", [1, 1])
    with pytest.raises(Halt):
        easy.source_visit("num", lambda r: (_ for _ in ()).throw(Halt()), max_rows=BIG)


# --- re-entry guard -------------------------------------------------------------------


def _refused_inside(session, relation, op):
    """Run `op(session)` from inside a visit callback and return what it raised."""
    raised: list[BaseException] = []

    def visit(_row):
        try:
            op(session)
        except BaseException as exc:  # noqa: BLE001 -- recorded for asserts
            raised.append(exc)
        return False

    session.source_visit(relation, visit, max_rows=BIG)
    assert len(raised) == 1, "the guarded call did not raise"
    return raised[0]


_EASY_GUARDED = {
    "insert": lambda s: s.insert("num", [5, 5]),
    "remove": lambda s: s.remove("num", [1, 1]),
    "insert_with_dedupe": lambda s: s.insert_with_dedupe("num", [5, 5]),
    "insert_sym": lambda s: s.insert_sym("edge", "p", "q"),
    "remove_sym": lambda s: s.remove_sym("edge", "a", "b"),
    "set_delta_callback": lambda s: s.set_delta_callback(lambda ev: None),
    "step": lambda s: s.step(),
    "snapshot": lambda s: s.snapshot("reach"),
    "make_compound": lambda s: s.make_compound("f", [CompoundArg(ColumnType.INT64, 1)]),
    "source_visit": lambda s: s.source_visit("num", lambda r: None, max_rows=BIG),
    "source_rows": lambda s: s.source_rows("num", max_rows=BIG),
}


@pytest.mark.parametrize("name", sorted(_EASY_GUARDED))
def test_easy_mutation_inside_callback_is_refused(easy, name):
    easy.insert("num", [1, 1])
    easy.insert("edge", ["a", "b"])
    interned_before = easy._intern.size()
    pending_before = len(easy._pending_easy_inputs)
    exc = _refused_inside(easy, "num", _EASY_GUARDED[name])
    assert isinstance(exc, SourceQueryBusyError)
    assert name in str(exc)
    assert exc.status is SourceQueryStatus.BUSY
    assert exc.relation == "num"
    assert exc.visited == 0
    assert exc.max_rows is None
    # Refused before any side effect.
    assert easy._mode is _Mode.UNSET
    assert easy._intern.size() == interned_before
    assert len(easy._pending_easy_inputs) == pending_before
    assert Counter(easy.source_rows("num", max_rows=BIG)) == Counter({(1, 1): 1})
    # And usable again after the visit.
    easy.insert("num", [2, 2])
    assert len(easy.source_rows("num", max_rows=BIG)) == 2


def test_nested_visit_is_refused_by_pyrewire_not_c(easy, monkeypatch):
    easy.insert("num", [1, 1])
    real = LIB.wirelog_easy_source_visit
    calls = []

    class Counting:
        def __call__(self, *args):
            calls.append(args[1])
            return real(*args)

    monkeypatch.setattr(LIB, "wirelog_easy_source_visit", Counting(), raising=False)
    exc = _refused_inside(easy, "num", _EASY_GUARDED["source_visit"])
    assert isinstance(exc, SourceQueryBusyError)
    assert "source_visit" in str(exc)
    assert len(calls) == 1


def test_intern_is_allowed_inside_callback(easy):
    easy.insert("num", [1, 1])
    ids = []
    easy.source_visit("num", lambda r: ids.append(easy.intern("zz")), max_rows=BIG)
    assert ids == [easy.intern("zz")]


def test_other_session_is_usable_inside_callback(easy):
    easy.insert("num", [1, 1])
    with EasySession(EASY_SRC) as other:
        other.insert("num", [2, 2])
        inner = []

        def visit(_row):
            other.insert("num", [3, 3])
            inner.extend(other.source_rows("num", max_rows=BIG))

        easy.source_visit("num", visit, max_rows=BIG)
        assert Counter(inner) == Counter({(2, 2): 1, (3, 3): 1})


def test_callback_runs_on_caller_thread(easy):
    easy.insert("num", [1, 1])
    threads = []
    easy.source_visit("num", lambda r: threads.append(threading.get_ident()), max_rows=BIG)
    assert threads == [threading.get_ident()]


def test_other_thread_blocks_until_visit_ends(easy):
    easy.insert("num", [1, 1])
    entered = threading.Event()
    done = threading.Event()
    order = []

    def writer():
        entered.wait()
        easy.insert("num", [2, 2])
        order.append("insert")
        done.set()

    t = threading.Thread(target=writer)
    t.start()

    def visit(_row):
        entered.set()
        # The writer passes the guard (other thread) and blocks on the lock.
        assert not done.wait(0.2)
        order.append("visit")

    easy.source_visit("num", visit, max_rows=BIG)
    t.join(5)
    assert order == ["visit", "insert"]
    assert len(easy.source_rows("num", max_rows=BIG)) == 2


def test_unlocked_session_refuses_cross_thread_mutation():
    s = EasySession(EASY_SRC, lock=False)
    try:
        s.insert("num", [1, 1])
        raised = []

        def writer():
            try:
                s.insert("num", [2, 2])
            except BaseException as exc:  # noqa: BLE001
                raised.append(exc)

        def visit(_row):
            t = threading.Thread(target=writer)
            t.start()
            t.join(5)

        s.source_visit("num", visit, max_rows=BIG)
        assert len(raised) == 1 and isinstance(raised[0], SourceQueryBusyError)
    finally:
        s.close()


def _run_child(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_easy_close_inside_callback_is_refused_in_child():
    # A regression here would reach wirelog_easy_close inside the
    # callback, which aborts the process; run it out of process.
    proc = _run_child("""
        from pyrewire import EasySession, SourceQueryBusyError
        s = EasySession(".decl num(a: int64)\\n")
        s.insert("num", [1])
        out = []
        def visit(row):
            try:
                s.close()
            except SourceQueryBusyError as exc:
                out.append(type(exc).__name__ + ":" + str(exc))
        s.source_visit("num", visit, max_rows=10)
        assert not s._closed
        s.close()
        print(out[0])
        """)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.startswith("SourceQueryBusyError:")
    assert "close" in proc.stdout


def test_status_error_is_never_an_empty_result(easy):
    with pytest.raises(SourceQueryError):
        easy.source_rows("inl", max_rows=BIG)


def test_source_visit_result_is_exported_and_frozen():
    import dataclasses

    import pyrewire

    assert "SourceVisitResult" in pyrewire.__all__
    assert pyrewire.SourceVisitResult is SourceVisitResult
    result = SourceVisitResult(visited=1, complete=True)
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.visited = 2  # type: ignore[misc]
