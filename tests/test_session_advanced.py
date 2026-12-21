# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `pyrewire.session.Session` (#21).

The advanced API binds to wirelog's lower-level surface. Step/snapshot
behaviour depends on wirelog's stratifier and (per wirelog#852) is
sensitive to recursive-aggregation residue; these tests therefore stay
behavioural (return shapes, mode-machine semantics, lifetime) rather
than asserting specific delta counts.
"""

from __future__ import annotations

import gc

import pytest

from pyrewire._core.errors import ExecError, WirelogInternError, WirelogModeError
from pyrewire._ffi._enums import BackendKind, ColumnType
from pyrewire.compound import CompoundArg
from pyrewire.program import Program
from pyrewire.session import Session


def _simple_program() -> Program:
    return Program.from_string(
        ".decl edge(x: int32, y: int32)\n" ".decl reach(x: int32)\n" "reach(X) :- edge(X, _).\n"
    )


def test_create_default_backend_closes_cleanly():
    prog = _simple_program()
    with Session(prog) as s:
        assert s.program is prog


def test_create_columnar_backend():
    prog = _simple_program()
    with Session(prog, backend=BackendKind.COLUMNAR, num_workers=2):
        pass


def test_seed_intern_and_lookup():
    prog = _simple_program()
    with Session(prog) as s:
        s.seed_intern("alice", 42)
        assert s.intern_table.lookup(42) == "alice"
        assert s.intern_table.contains_value("alice")


def test_reject_intern_raises():
    prog = _simple_program()
    with Session(prog) as s:
        with pytest.raises(WirelogInternError):
            s.intern_table.intern("alice")  # no forward intern on advanced


def test_insert_empty_rows_is_noop():
    prog = _simple_program()
    with Session(prog) as s:
        s.insert("edge", [])  # must not raise / call FFI


def test_insert_row_shape_mismatch_raises():
    prog = _simple_program()
    with Session(prog) as s:
        with pytest.raises(ValueError):
            s.insert("edge", [(1, 2), (3,)])  # second row arity differs


def test_insert_zero_columns_raises():
    prog = _simple_program()
    with Session(prog) as s:
        with pytest.raises(ValueError):
            s.insert("edge", [()])


def test_insert_batch_runs():
    prog = _simple_program()
    with Session(prog) as s:
        s.insert("edge", [(i, i + 1) for i in range(1000)])


def test_close_is_idempotent():
    prog = _simple_program()
    s = Session(prog)
    s.close()
    s.close()


def test_program_kept_alive_after_caller_drops_reference():
    """Borrowed program: caller drops its handle but session keeps it alive."""
    prog = _simple_program()
    s = Session(prog)
    prog_id = id(prog)
    del prog
    gc.collect()
    # If GC freed the program the next FFI call would segfault. Touch it.
    s.insert("edge", [(1, 2)])
    assert id(s.program) == prog_id
    s.close()


def test_lock_disabled_path():
    """With lock=False, the wrapping context manager is a no-op."""
    prog = _simple_program()
    with Session(prog, lock=False) as s:
        s.insert("edge", [(1, 2)])


# ----------------------------------------------------------------------
# Mode machine
# ----------------------------------------------------------------------


def test_snapshot_after_step_raises_mode_error():
    """Once committed to INCREMENTAL, calling snapshot must raise."""
    prog = _simple_program()
    with Session(prog) as s:
        try:
            s.step()
        except Exception:
            # If wirelog rejects step on an empty program, force the
            # mode commit through insert (which is also INCREMENTAL).
            s.insert("edge", [(1, 2)])
        with pytest.raises(WirelogModeError):
            s.snapshot()


def test_step_after_snapshot_raises_mode_error():
    prog = _simple_program()
    with Session(prog) as s:
        try:
            s.snapshot()
        except Exception:
            # If wirelog rejects snapshot on an empty program, commit
            # the QUERY mode by hand via the internal helper. (The mode
            # machine is committed BEFORE the FFI call returns.)
            pass
        with pytest.raises(WirelogModeError):
            s.step()


def test_set_delta_callback_commits_incremental_mode():
    prog = _simple_program()

    seen: list = []

    def on_delta(rel, vals, diff):
        seen.append((rel, vals, diff))

    with Session(prog) as s:
        s.set_delta_callback(on_delta)
        with pytest.raises(WirelogModeError):
            s.snapshot()


def test_clear_delta_callback_after_set():
    prog = _simple_program()
    with Session(prog) as s:
        s.set_delta_callback(lambda r, v, d: None)
        s.set_delta_callback(None)  # idempotent clear path


# ----------------------------------------------------------------------
# A closed program (#237)
# ----------------------------------------------------------------------

# `n` has an inline fact for `preview_inline_facts`; the source calls use `m`,
# because wirelog refuses them for a relation with inline facts.
_CLOSED_SRC = ".decl n(a: int64)\n.decl m(a: int64)\n.decl o(a: int64)\no(X) :- n(X).\nn(5).\n"


def _make_compound(s: Session) -> object:
    return s.make_compound("f", [CompoundArg(ColumnType.INT64, 1)])


# Every public `Session` call that passes the session handle to wirelog.
_CLOSED_PROGRAM_CALLS = {
    "insert": lambda s: s.insert("n", [(2,)]),
    "remove": lambda s: s.remove("n", [(2,)]),
    "insert_batch": lambda s: s.insert_batch("n", [[2]]),
    "remove_batch": lambda s: s.remove_batch("n", [[2]]),
    "insert_typed": lambda s: s.insert_typed("n", [(2,)]),
    "remove_typed": lambda s: s.remove_typed("n", [(2,)]),
    "step": lambda s: s.step(),
    "step_typed": lambda s: s.step_typed(),
    "set_delta_callback": lambda s: s.set_delta_callback(lambda *a: None),
    "set_typed_delta_callback": lambda s: s.set_typed_delta_callback(lambda *a: None),
    "snapshot": lambda s: s.snapshot(),
    "snapshot_typed": lambda s: s.snapshot_typed(),
    "snapshot_arrays": lambda s: s.snapshot_arrays(),
    "source_visit": lambda s: s.source_visit("m", lambda row: True, max_rows=9),
    "source_rows": lambda s: s.source_rows("m", max_rows=9),
    "source_count": lambda s: s.source_count("m", (1,), max_rows=9),
    "source_count_symbol": lambda s: s.source_count("m", ("zz",), max_rows=9),
    "source_key_exists": lambda s: s.source_key_exists("m", 1, max_rows=9),
    "source_key_exists_symbol": lambda s: s.source_key_exists("m", "zz", max_rows=9),
    "source_validate": lambda s: s.source_validate("m"),
    "source_validate_ncols": lambda s: s.source_validate("m", 1),
    "lookup_symbol": lambda s: s.lookup_symbol("zz"),
    "make_compound": _make_compound,
    "preview_inline_facts": lambda s: s.preview_inline_facts("n"),
}
_QUERY_CALLS = {"snapshot", "snapshot_typed", "snapshot_arrays"}
_INCREMENTAL_CALLS = {
    "insert",
    "remove",
    "insert_batch",
    "remove_batch",
    "insert_typed",
    "remove_typed",
    "step",
    "step_typed",
    "set_delta_callback",
    "set_typed_delta_callback",
}

# What the session did before its program was closed.
_PRIOR_USE = {
    "fresh": lambda s: None,
    "inserted": lambda s: s.insert("n", [(1,)]),
    "stepped": lambda s: (s.insert("n", [(1,)]), s.step()),
    "stepped_typed": lambda s: (s.insert("n", [(1,)]), s.step_typed()),
    "snapshotted": lambda s: s.snapshot(),
}


@pytest.mark.parametrize("prior", sorted(_PRIOR_USE))
@pytest.mark.parametrize("name", sorted(_CLOSED_PROGRAM_CALLS))
def test_session_refuses_a_closed_program(name, prior):
    incremental_prior = prior in {"inserted", "stepped", "stepped_typed"}
    if (name in _QUERY_CALLS and incremental_prior) or (
        name in _INCREMENTAL_CALLS and prior == "snapshotted"
    ):
        pytest.skip("the session is in the other mode")
    if name == "snapshot_arrays":
        pytest.importorskip("numpy")
    program = Program.from_string(_CLOSED_SRC)
    s = Session(program)
    _PRIOR_USE[prior](s)
    program.close()
    armed = s._delta_cb
    with pytest.raises(ExecError, match="^Program is closed$"):
        _CLOSED_PROGRAM_CALLS[name](s)
    assert s._delta_cb is armed  # the callback was not touched
    s.close()
    assert s._freed


def test_a_closed_session_is_reported_before_a_closed_program():
    program = Program.from_string(_CLOSED_SRC)
    s = Session(program)
    program.close()
    s.close()
    with pytest.raises(ExecError, match="^session is closed$"):
        s.step()


@pytest.mark.parametrize("prior", sorted(_PRIOR_USE))
def test_session_closes_after_its_program(prior):
    program = Program.from_string(_CLOSED_SRC)
    s = Session(program)
    _PRIOR_USE[prior](s)
    program.close()
    s.close()
    s.close()
    assert s._freed


def test_session_with_block_exits_after_its_program_is_closed():
    program = Program.from_string(_CLOSED_SRC)
    with Session(program) as s:
        s.insert("n", [(1,)])
        program.close()
    assert s._freed


def test_session_is_collected_after_its_program_is_closed():
    import weakref

    program = Program.from_string(_CLOSED_SRC)
    s = Session(program)
    s.insert("n", [(1,)])
    program.close()
    ref = weakref.ref(s)
    del s
    gc.collect()
    assert ref() is None


@pytest.mark.parametrize("setter", ["set_delta_callback", "set_typed_delta_callback"])
@pytest.mark.parametrize("armed", [False, True])
def test_clearing_a_callback_works_after_the_program_is_closed(setter, armed):
    program = Program.from_string(_CLOSED_SRC)
    s = Session(program)
    if armed:
        getattr(s, setter)(lambda *a: None)
    program.close()
    getattr(s, setter)(None)
    assert s._delta_cb is None
    s.close()
