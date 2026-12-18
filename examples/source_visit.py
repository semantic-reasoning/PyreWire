# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Inspect the host source of a relation with `source_visit` (#205).

A *source visit* reports the rows the host itself inserted into a
relation and has not removed. It never evaluates, and it never reports
rows that rules derived. That makes it the right tool for questions like
"what did my application feed in?" -- as opposed to `step()` /
`snapshot()`, which report the model.

This example shows:

1. Host source vs model: `reach` is a rule head, but the host also
   inserts one `reach` row directly. `source_rows("reach")` returns only
   that row; the model (from `step()`) also holds the derived rows.
2. Early stop: the visit callback returns `False` at the first match.
3. Bounded work: `max_rows` is required. A relation with more source
   rows than the bound raises `SourceQueryWorkLimitError`, after
   `exc.visited` callbacks already ran; the visit is not resumable.
4. Symbol columns come back as `str`.
5. No mutation from inside the callback: the session is reserved while
   the callback runs, so `insert` there raises `SourceQueryBusyError`.
   (Closing the session there would abort the process in C; PyreWire
   refuses it the same way.)
6. `AsyncEasySession.source_visit`: the callback is a plain function
   that runs on the proxy's worker thread, not on the event loop. It
   can stop early the same way. Calling the same proxy from inside it
   (here through `asyncio.run_coroutine_threadsafe`) raises
   `SourceQueryBusyError` instead of deadlocking, because that call
   would queue behind the visit it is waiting in.

Requires wirelog 0.73.0 or newer; older engines raise
`WirelogVersionError`.
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from pyrewire import (
    AsyncEasySession,
    EasySession,
    SourceQueryBusyError,
    SourceQueryWorkLimitError,
)

SRC = """
.decl edge(a: symbol, b: symbol)
.decl reach(a: symbol, b: symbol)
reach(X, Y) :- edge(X, Y).
reach(X, Z) :- reach(X, Y), edge(Y, Z).
"""

EDGES = [("a", "b"), ("b", "c"), ("c", "d"), ("d", "e")]

# Generous bound for the small relations here; real code should pick a
# bound that matches what it is prepared to scan.
MAX_ROWS = 1_000


async def _async_visit() -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    async with AsyncEasySession(SRC) as s:
        for edge in EDGES:
            await s.insert("edge", list(edge))
        threads: list[str] = []
        refused: list[str] = []

        def visit(row: tuple[object, ...]) -> bool:
            threads.append(threading.current_thread().name)
            try:
                # Bound every wait from inside a callback.
                asyncio.run_coroutine_threadsafe(s.insert("edge", ["e", "f"]), loop).result(5)
            except SourceQueryBusyError as exc:
                refused.append(type(exc).__name__)
            return False  # stop after the first row

        result = await s.source_visit("edge", visit, max_rows=MAX_ROWS)
        # After the visit returns, the proxy accepts writes again.
        await s.insert("edge", ["e", "f"])
        rows = await s.source_rows("edge", max_rows=MAX_ROWS)
    return {
        "async_visited": result.visited,
        "async_complete": result.complete,
        "async_on_worker": bool(threads) and threads[0].startswith("pyrewire-async"),
        "async_refused_reentry": refused[0] if refused else None,
        "async_rows_after": len(rows),
    }


def run() -> dict[str, Any]:
    with EasySession(SRC) as s:
        for edge in EDGES:
            s.insert("edge", list(edge))
        # A row the host puts straight into the rule head.
        s.insert("reach", ["x", "y"])

        # 1. The model: everything step() derives for `reach`.
        derived = sorted(row for rel, row, diff in s.step() if rel == "reach" and diff > 0)
        # The host source of `reach`: only the inserted row.
        host_reach = s.source_rows("reach", max_rows=MAX_ROWS)

        # 4. Symbol columns decode to str.
        edge_rows = s.source_rows("edge", max_rows=MAX_ROWS)

        # 2. Stop at the first edge that does not start at "a".
        found: list[tuple[object, ...]] = []

        def first_not_from_a(row: tuple[object, ...]) -> bool:
            if row[0] != "a":
                found.append(row)
                return False  # stop the visit
            return True  # keep going (None would also continue)

        result = s.source_visit("edge", first_not_from_a, max_rows=MAX_ROWS)

        # 3. A bound smaller than the relation.
        try:
            s.source_rows("edge", max_rows=2)
            work_limit_visited = -1
        except SourceQueryWorkLimitError as exc:
            work_limit_visited = exc.visited

        # 5. Mutating the session from inside the callback is refused.
        refused: list[str] = []

        def try_insert(_row: tuple[object, ...]) -> bool:
            try:
                s.insert("edge", ["e", "f"])
            except SourceQueryBusyError as exc:
                refused.append(type(exc).__name__)
            return False

        s.source_visit("edge", try_insert, max_rows=MAX_ROWS)
        # After the visit returns, the session accepts writes again.
        s.insert("edge", ["e", "f"])

    return {
        "host_reach": host_reach,
        "derived_reach": derived,
        "edge_rows": edge_rows,
        "first_match": found[0] if found else None,
        "early_stop_complete": result.complete,
        "work_limit_visited": work_limit_visited,
        "refused_mutation": refused[0] if refused else None,
        **asyncio.run(_async_visit()),
    }


if __name__ == "__main__":
    for key, value in run().items():
        print(f"{key}: {value}")
