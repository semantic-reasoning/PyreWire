# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `EasySession.step` / `set_delta_callback` / `snapshot` (#10 + #11)."""

from __future__ import annotations

import os

import pytest

from pyrewire._core.errors import WirelogModeError
from pyrewire.helpers import make_safe_print_delta
from pyrewire.session import EasySession

SRC = """
.decl edge(x: int32, y: int32)
.decl reach(x: int32)
reach(X) :- edge(X, _).
"""


def test_step_returns_list_of_decoded_deltas():
    """`step()` must return a `list[Delta]` even if it's empty —
    wirelog may stage events across multiple step() calls."""
    with EasySession(SRC) as s:
        s.insert("edge", [1, 2])
        s.insert("edge", [2, 3])
        for _ in range(5):  # drive to a fixed point
            deltas = s.step()
            assert isinstance(deltas, list)
            for d in deltas:
                assert isinstance(d, tuple) and len(d) == 3


def test_step_preserves_insert_buffers_until_evaluation_issue_863():
    """Regression for wirelog#863: Python-side bookkeeping between
    insert() and step() must not let ctypes input buffers be reclaimed."""
    src = """
    .decl edge(x: int32, y: int32)
    .decl reach(x: int32, y: int32)
    reach(X, Y) :- edge(X, Y).
    reach(X, Y) :- edge(X, Z), reach(Z, Y).
    """
    with EasySession(src) as s:
        s.insert("edge", [1, 2])
        s.insert("edge", [2, 3])
        # Hold live Python allocations across step() so the allocator
        # is exercised in the same window where step() does its mode /
        # callback bookkeeping — a regression guard for the input
        # buffer lifetime fix (570822c). `del` after step() releases
        # them and keeps the variable's role visible to the linter.
        filler = [b"edge" for _ in range(32)]
        deltas_1 = s.step()
        del filler
        assert {row for rel, row, diff in deltas_1 if rel == "reach" and diff > 0} == {
            (1, 2),
            (1, 3),
            (2, 3),
        }

        s.insert("edge", [3, 4])
        filler = [b"edge" for _ in range(32)]
        deltas_2 = s.step()
        del filler
        reach_added = {row for rel, row, diff in deltas_2 if rel == "reach" and diff > 0}
        assert (3, 4) in reach_added


def test_step_with_callback_does_not_raise():
    """Setting a delta callback and driving step() must not raise.
    Whether wirelog buffers events for delivery is a separate
    upstream contract (wirelog#852 / wirelog#859); this test only
    asserts that the Python wiring is sound."""
    received: list = []

    def cb(event):
        received.append(event)

    with EasySession(SRC) as s:
        s.set_delta_callback(cb)
        s.insert("edge", [1, 2])
        for _ in range(3):
            out = s.step()
            assert isinstance(out, list)


def test_set_delta_callback_clears_with_none():
    """Calling `set_delta_callback(None)` after a successful set must
    not raise."""
    with EasySession(SRC) as s:
        s.set_delta_callback(lambda _e: None)
        s.set_delta_callback(None)


def test_step_after_snapshot_raises_mode_error():
    with EasySession(SRC) as s:
        # First snapshot commits QUERY mode.
        s.snapshot("reach")
        with pytest.raises(WirelogModeError):
            s.step()


def test_snapshot_after_step_raises_mode_error():
    with EasySession(SRC) as s:
        s.insert("edge", [1, 2])
        s.step()  # commits INCREMENTAL
        with pytest.raises(WirelogModeError):
            s.snapshot("reach")


def test_set_delta_callback_rejects_wirelog_print_delta():
    """Passing the C entry point directly must raise — that function
    aborts the process on missing reverse-intern."""
    from pyrewire._ffi import LIB

    if not hasattr(LIB, "wirelog_easy_print_delta"):
        pytest.skip("wirelog build does not export wirelog_easy_print_delta")
    with EasySession(SRC) as s:
        with pytest.raises(TypeError, match="abort"):
            s.set_delta_callback(LIB.wirelog_easy_print_delta)


def test_set_delta_callback_accepts_safe_print_delta():
    """The supplied safe replacement passes the guard cleanly."""
    with EasySession(SRC) as s:
        safe = make_safe_print_delta(s._intern, file=open(os.devnull, "w"))
        s.set_delta_callback(safe)


def test_snapshot_returns_list_of_tuples():
    with EasySession(SRC) as s:
        rows = s.snapshot("reach")
        assert isinstance(rows, list)
        for r in rows:
            assert isinstance(r, tuple)
