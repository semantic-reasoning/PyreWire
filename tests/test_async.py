# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `pyrewire.asyncio_session` (#29)."""

from __future__ import annotations

import asyncio
import threading
import time

import pytest

from pyrewire.asyncio_session import (
    AsyncBatchProgram,
    AsyncEasySession,
    AsyncSession,
)
from pyrewire.program import Program

# ----------------------------------------------------------------------
# AsyncEasySession
# ----------------------------------------------------------------------


def test_async_easy_lifecycle():
    async def run() -> None:
        async with AsyncEasySession(".decl x(a: int32)\n") as s:
            await s.insert("x", [1])
            await s.insert("x", [2])

    asyncio.run(run())


def test_async_easy_intern_returns_id():
    async def run() -> None:
        async with AsyncEasySession(".decl name(s: symbol)\n") as s:
            i = await s.intern("alice")
            assert isinstance(i, int)

    asyncio.run(run())


def test_async_easy_insert_sym():
    async def run() -> None:
        async with AsyncEasySession(".decl name(s: symbol)\n") as s:
            await s.insert_sym("name", "alice")

    asyncio.run(run())


def test_async_easy_preview_and_dedupe():
    async def run() -> None:
        src = ".decl edge(x: int32, y: int32)\nedge(1, 2).\n"
        async with AsyncEasySession(src) as s:
            rows = await s.preview_inline_facts("edge")
            assert (1, 2) in rows
            assert (await s.insert_with_dedupe("edge", [1, 2])) is False
            assert (await s.insert_with_dedupe("edge", [3, 4])) is True

    asyncio.run(run())


def test_async_session_preview_inline_facts():
    async def run() -> None:
        prog = Program.from_string(".decl edge(x: int32, y: int32)\nedge(1, 2).\n")
        async with AsyncSession(prog) as s:
            rows = await s.preview_inline_facts("edge")
            assert (1, 2) in rows

    asyncio.run(run())


def test_async_easy_use_outside_with_raises():
    """Calling proxy methods before __aenter__ surfaces a runtime error."""

    async def run() -> None:
        s = AsyncEasySession(".decl x(a: int32)\n")
        with pytest.raises(RuntimeError):
            await s.intern("alice")
        await s.aclose()

    asyncio.run(run())


# ----------------------------------------------------------------------
# AsyncSession
# ----------------------------------------------------------------------


def test_async_session_lifecycle():
    async def run() -> None:
        prog = Program.from_string(".decl edge(x: int32, y: int32)\n")
        async with AsyncSession(prog) as s:
            await s.insert("edge", [(1, 2), (3, 4)])

    asyncio.run(run())


# ----------------------------------------------------------------------
# AsyncBatchProgram
# ----------------------------------------------------------------------


def test_async_batch_evaluate():
    async def run() -> None:
        src = (
            ".decl edge(x: int32, y: int32)\n"
            ".decl reach(x: int32)\n"
            "edge(1, 2).\n"
            "reach(X) :- edge(X, _).\n"
        )
        async with AsyncBatchProgram(src=src) as bp:
            await bp.optimize()
            res = await bp.evaluate()
            try:
                # Just verify the handle is non-null via cardinality call.
                assert res.cardinality("reach") >= 0
            finally:
                res.close()

    asyncio.run(run())


def test_async_batch_xor_constructor_arg():
    async def run() -> None:
        with pytest.raises(ValueError):
            AsyncBatchProgram()  # neither src nor file
        with pytest.raises(ValueError):
            AsyncBatchProgram("x", file="y")  # both

    asyncio.run(run())


# ----------------------------------------------------------------------
# Concurrency
# ----------------------------------------------------------------------


def test_two_async_sessions_run_in_parallel():
    """Two async sessions on independent thread pools complete via gather."""

    async def one(label: int) -> int:
        async with AsyncEasySession(".decl x(a: int32)\n") as s:
            await s.insert("x", [label])
            return label

    async def run() -> None:
        out = await asyncio.gather(one(1), one(2), one(3))
        assert set(out) == {1, 2, 3}

    asyncio.run(run())


def test_aclose_idempotent():
    async def run() -> None:
        s = AsyncEasySession(".decl x(a: int32)\n")
        await s.aclose()
        await s.aclose()

    asyncio.run(run())


def test_aclose_does_not_block_the_event_loop():
    # aclose() waits for the worker without blocking the loop thread, so
    # a running job that needs the loop can still finish (#217).
    async def run() -> None:
        loop = asyncio.get_running_loop()
        s = AsyncEasySession(".decl x(a: int64)\n")
        await s.__aenter__()
        started, gate = threading.Event(), threading.Event()

        def blocker() -> bool:
            started.set()
            return gate.wait(5)

        job = asyncio.ensure_future(s._call(blocker))
        assert await loop.run_in_executor(None, started.wait, 5)
        closer = asyncio.ensure_future(s.aclose())
        t0 = time.monotonic()
        await asyncio.sleep(0.05)  # needs the loop while aclose waits
        assert time.monotonic() - t0 < 2
        assert not closer.done()
        gate.set()
        assert await asyncio.wait_for(job, 5) is True
        await asyncio.wait_for(closer, 5)
        s._inner.close()

    asyncio.run(run())


def test_cancelled_aclose_still_lets_a_later_aclose_wait():
    # Cancelling aclose() must not leave a later aclose() returning while
    # the worker is still busy (#217).
    async def run() -> None:
        loop = asyncio.get_running_loop()
        s = AsyncEasySession(".decl x(a: int64)\n")
        await s.__aenter__()
        started, gate = threading.Event(), threading.Event()

        def blocker() -> bool:
            started.set()
            return gate.wait(5)

        job = asyncio.ensure_future(s._call(blocker))
        assert await loop.run_in_executor(None, started.wait, 5)
        first = asyncio.ensure_future(s.aclose())
        await asyncio.sleep(0.05)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        second = asyncio.ensure_future(s.aclose())
        await asyncio.sleep(0.05)
        assert not second.done()  # still waiting for the busy worker
        gate.set()
        await asyncio.wait_for(second, 5)
        assert job.done() and job.result() is True
        s._inner.close()

    asyncio.run(run())


# ----------------------------------------------------------------------
# Host source inspection (#208)
# ----------------------------------------------------------------------

_INSPECT_SRC = ".decl edge(a: symbol, b: symbol)\n.decl num(a: int64, b: int64)\n"


def _needs(predicate_name: str) -> None:
    from pyrewire._ffi import _source

    if not getattr(_source, predicate_name)():
        pytest.skip(f"loaded libwirelog lacks {predicate_name}")


def test_async_easy_source_inspection():
    _needs("has_source_inspection_api")

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("edge", ["a", "b"])
            await s.insert("edge", ["a", "b"])
            assert await s.source_count("edge", ["a", "b"], max_rows=10) == 2
            assert await s.source_count("edge", ["ghost", "b"], max_rows=10) == 0
            assert await s.source_key_exists("edge", "a", max_rows=10) is True
            assert await s.source_validate("edge") is None
            assert await s.lookup_symbol("ghost") is None
            assert await s.lookup_symbol("a") == await s.intern("a")

    asyncio.run(run())


def test_async_session_source_inspection():
    _needs("has_source_inspection_api")

    async def run() -> None:
        prog = Program.from_string(_INSPECT_SRC)
        try:
            async with AsyncSession(prog) as s:
                await s.insert("num", [[1, 2], [1, 2]])
                assert await s.source_count("num", [1, 2], max_rows=10) == 2
                assert await s.source_key_exists("num", 5, max_rows=10) is False
                await s.source_validate("num", 2)
                assert await s.lookup_symbol("ghost") is None
        finally:
            prog.close()

    asyncio.run(run())


def test_async_source_rows():
    _needs("has_source_visit_api")

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("edge", ["a", "b"])
            assert await s.source_rows("edge", max_rows=10) == [("a", "b")]
        prog = Program.from_string(_INSPECT_SRC)
        try:
            async with AsyncSession(prog) as a:
                await a.insert("num", [[1, 2]])
                assert await a.source_rows("num", max_rows=10) == [(1, 2)]
        finally:
            prog.close()

    asyncio.run(run())


def test_async_source_errors_propagate():
    _needs("has_source_inspection_api")
    from pyrewire import SourceQueryUnknownRelationError

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            with pytest.raises(SourceQueryUnknownRelationError):
                await s.source_count("nope", [1], max_rows=10)

    asyncio.run(run())


def test_async_zero_width_visit_is_unsupported():
    _needs("has_source_visit_api")
    from pyrewire import SourceQueryUnsupportedError

    async def run() -> None:
        async with AsyncEasySession(".decl z()\n.decl num(a: int64)\n") as s:
            with pytest.raises(SourceQueryUnsupportedError):
                await s.source_rows("z", max_rows=10)

    asyncio.run(run())


# ----------------------------------------------------------------------
# Async source visit (#217)
# ----------------------------------------------------------------------

_WAIT = 5  # every blocking wait is bounded: a broken guard fails, not hangs


def test_async_source_visit_easy_rows_and_result():
    _needs("has_source_visit_api")
    from pyrewire import SourceVisitResult

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("edge", ["a", "b"])
            await s.insert("edge", ["b", "c"])
            seen: list[tuple[object, ...]] = []
            result = await s.source_visit("edge", seen.append, max_rows=10)
            assert result == SourceVisitResult(visited=2, complete=True)
            assert sorted(seen) == [("a", "b"), ("b", "c")]

    asyncio.run(run())


def test_async_source_visit_session_rows():
    _needs("has_source_visit_api")

    async def run() -> None:
        prog = Program.from_string(_INSPECT_SRC)
        try:
            async with AsyncSession(prog) as s:
                await s.insert("num", [[1, 2], [3, 4]])
                seen: list[tuple[object, ...]] = []
                result = await s.source_visit("num", seen.append, max_rows=10)
                assert result.complete and result.visited == 2
                assert sorted(seen) == [(1, 2), (3, 4)]
        finally:
            prog.close()

    asyncio.run(run())


def test_async_source_visit_stop_and_work_limit():
    _needs("has_source_visit_api")
    from pyrewire import SourceQueryWorkLimitError

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            for i in range(3):
                await s.insert("num", [i, i])
            result = await s.source_visit("num", lambda row: False, max_rows=10)
            assert (result.visited, result.complete) == (1, False)
            with pytest.raises(SourceQueryWorkLimitError) as info:
                await s.source_visit("num", lambda row: None, max_rows=2)
            assert info.value.visited == 2

    asyncio.run(run())


def test_async_source_visit_exceptions_propagate():
    _needs("has_source_visit_api")

    class Halt(BaseException):
        pass

    def boom(row: object) -> None:
        raise ValueError("boom")

    def halt(row: object) -> None:
        raise Halt

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("num", [1, 2])
            with pytest.raises(ValueError, match="boom"):
                await s.source_visit("num", boom, max_rows=10)
            with pytest.raises(Halt):
                await s.source_visit("num", halt, max_rows=10)
            assert await s.source_rows("num", max_rows=10) == [(1, 2)]

    asyncio.run(run())


def test_async_source_visit_runs_on_the_worker_thread():
    _needs("has_source_visit_api")

    async def run() -> None:
        loop_thread = threading.current_thread()
        threads: list[threading.Thread] = []
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("num", [1, 2])
            await s.source_visit(
                "num", lambda row: threads.append(threading.current_thread()), max_rows=10
            )
        assert len(threads) == 1
        assert threads[0] is not loop_thread
        assert threads[0].name.startswith("pyrewire-async")

    asyncio.run(run())


def _reenter(loop, coro_factory):
    """From inside a visit: run a coroutine on the loop and wait for it."""
    return asyncio.run_coroutine_threadsafe(coro_factory(), loop).result(_WAIT)


def test_async_source_visit_refuses_reentry_through_the_loop():
    _needs("has_source_visit_api")
    from pyrewire import SourceQueryBusyError

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("num", [1, 2])
            caught: list[BaseException] = []

            def visit(row: object) -> None:
                for factory in (
                    lambda: s.insert("num", [9, 9]),
                    lambda: s.source_rows("num", max_rows=10),
                    lambda: s.source_visit("num", lambda r: None, max_rows=10),
                    lambda: s.aclose(),
                ):
                    try:
                        _reenter(loop, factory)
                    except SourceQueryBusyError as exc:
                        caught.append(exc)

            await s.source_visit("num", visit, max_rows=10)
            assert len(caught) == 4
            assert all(exc.relation == "num" for exc in caught)
            # Nothing ran, and the proxy is usable afterwards.
            assert await s.source_rows("num", max_rows=10) == [(1, 2)]
            await s.insert("num", [3, 4])
            assert sorted(await s.source_rows("num", max_rows=10)) == [(1, 2), (3, 4)]

    asyncio.run(run())


def test_async_source_visit_refuses_reentry_through_asyncio_run():
    _needs("has_source_visit_api")
    from pyrewire import SourceQueryBusyError

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("num", [1, 2])
            caught: list[BaseException] = []

            def visit(row: object) -> None:
                try:
                    asyncio.run(s.insert("num", [9, 9]))
                except SourceQueryBusyError as exc:
                    caught.append(exc)

            await s.source_visit("num", visit, max_rows=10)
            assert len(caught) == 1
            assert await s.source_rows("num", max_rows=10) == [(1, 2)]

    asyncio.run(run())


def test_async_source_visit_refuses_aclose_while_another_aclose_waits():
    # A concurrent aclose() waits for the visit; an aclose() from the
    # callback would wait for that shutdown and must be refused.
    _needs("has_source_visit_api")
    from pyrewire import SourceQueryBusyError

    async def run() -> None:
        loop = asyncio.get_running_loop()
        s = AsyncEasySession(_INSPECT_SRC)
        await s.__aenter__()
        await s.insert("num", [1, 2])
        entered, gate = threading.Event(), threading.Event()
        caught: list[BaseException] = []

        def visit(row: object) -> None:
            entered.set()
            assert gate.wait(_WAIT)
            try:
                _reenter(loop, lambda: s.aclose())
            except SourceQueryBusyError as exc:
                caught.append(exc)

        inner = s._inner
        visiting = asyncio.ensure_future(s.source_visit("num", visit, max_rows=10))
        assert await loop.run_in_executor(None, entered.wait, _WAIT)
        closer = asyncio.ensure_future(s.aclose())
        await asyncio.sleep(0.05)
        gate.set()
        await asyncio.wait_for(visiting, _WAIT)
        await asyncio.wait_for(closer, _WAIT)
        assert len(caught) == 1
        inner.close()

    asyncio.run(run())


def test_dropped_proxy_is_collected_and_its_worker_exits():
    # The worker thread must not keep an unclosed proxy alive (#217).
    import gc
    import weakref

    async def run() -> None:
        before = set(threading.enumerate())
        s = AsyncEasySession(".decl x(a: int64)\n")
        await s.__aenter__()
        await s.insert("x", [1])
        # This proxy's worker, not one another test may have left behind.
        (worker,) = [
            t for t in set(threading.enumerate()) - before if t.name.startswith("pyrewire-async")
        ]
        ref = weakref.ref(s)
        inner = s._inner
        del s
        gc.collect()
        try:
            assert ref() is None
            await asyncio.get_running_loop().run_in_executor(None, worker.join, _WAIT)
            assert not worker.is_alive()
        finally:
            inner.close()

    asyncio.run(run())


def test_async_source_visit_other_proxy_is_usable():
    _needs("has_source_visit_api")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncEasySession(_INSPECT_SRC) as a, AsyncEasySession(_INSPECT_SRC) as b:
            await a.insert("num", [1, 2])

            def visit(row: tuple[object, ...]) -> None:
                _reenter(loop, lambda: b.insert("num", list(row)))

            await a.source_visit("num", visit, max_rows=10)
            assert await b.source_rows("num", max_rows=10) == [(1, 2)]

    asyncio.run(run())


def test_async_source_visit_refuses_a_cycle_across_proxies():
    _needs("has_source_visit_api")
    from pyrewire import SourceQueryBusyError

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncEasySession(_INSPECT_SRC) as a, AsyncEasySession(_INSPECT_SRC) as b:
            await a.insert("num", [1, 2])
            await b.insert("num", [3, 4])
            caught: list[BaseException] = []

            def visit_b(row: object) -> None:
                try:
                    _reenter(loop, lambda: a.insert("num", [9, 9]))
                except SourceQueryBusyError as exc:
                    caught.append(exc)

            def visit_a(row: object) -> None:
                _reenter(loop, lambda: b.source_visit("num", visit_b, max_rows=10))

            await a.source_visit("num", visit_a, max_rows=10)
            assert len(caught) == 1
            assert await a.source_rows("num", max_rows=10) == [(1, 2)]

    asyncio.run(run())


def test_async_source_visit_queues_concurrent_calls_behind_it():
    _needs("has_source_visit_api")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("num", [1, 2])
            entered, gate = threading.Event(), threading.Event()
            order: list[str] = []

            def visit(row: object) -> None:
                entered.set()
                assert gate.wait(_WAIT)
                order.append("visit-end")

            visiting = asyncio.ensure_future(s.source_visit("num", visit, max_rows=10))
            assert await loop.run_in_executor(None, entered.wait, _WAIT)

            async def other() -> None:
                await s.insert("num", [3, 4])
                order.append("insert-done")

            inserting = asyncio.ensure_future(other())
            await asyncio.sleep(0.05)
            assert not inserting.done()  # queued, not refused
            gate.set()
            await asyncio.wait_for(visiting, _WAIT)
            await asyncio.wait_for(inserting, _WAIT)
            assert order == ["visit-end", "insert-done"]
            assert sorted(await s.source_rows("num", max_rows=10)) == [(1, 2), (3, 4)]

    asyncio.run(run())


def test_async_source_visit_tasks_started_inside_may_use_the_proxy_later():
    # A task started from the callback inherits its context; once the
    # visit has returned, that task must not be refused (#217).
    _needs("has_source_visit_api")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncEasySession(_INSPECT_SRC) as s:
            await s.insert("num", [1, 2])
            visit_done = asyncio.Event()
            spawned: list[asyncio.Future[None]] = []

            async def later() -> None:
                await visit_done.wait()
                await s.insert("num", [3, 4])

            def visit(row: object) -> None:
                spawned.append(asyncio.run_coroutine_threadsafe(later(), loop))

            await s.source_visit("num", visit, max_rows=10)
            visit_done.set()
            await asyncio.wait_for(asyncio.wrap_future(spawned[0]), _WAIT)
            assert sorted(await s.source_rows("num", max_rows=10)) == [(1, 2), (3, 4)]

    asyncio.run(run())


def test_async_source_visit_after_close_raises_runtime_error():
    _needs("has_source_visit_api")

    async def run() -> None:
        s = AsyncEasySession(_INSPECT_SRC)
        async with s:
            pass
        with pytest.raises(RuntimeError):
            await s.source_visit("num", lambda row: None, max_rows=10)

    asyncio.run(run())


async def _start_blocked_visit(s, calls, gate):
    """Start a visit over 3 rows whose first callback blocks on `gate`.

    Returns the task once the first callback is running.
    """
    loop = asyncio.get_running_loop()
    for i in range(3):
        await s.insert("num", [i, i])
    entered = threading.Event()

    def visit(row: object) -> None:
        calls.append(row)
        entered.set()
        assert gate.wait(_WAIT)

    task = asyncio.ensure_future(s.source_visit("num", visit, max_rows=10))
    assert await loop.run_in_executor(None, entered.wait, _WAIT)
    return task


def test_async_source_visit_stops_at_the_next_row_when_cancelled():
    _needs("has_source_visit_api")

    async def run() -> None:
        async with AsyncEasySession(_INSPECT_SRC) as s:
            calls: list[object] = []
            gate = threading.Event()
            task = await _start_blocked_visit(s, calls, gate)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            gate.set()
            # Queued behind the visit, so the visit has ended by now.
            assert len(await s.source_rows("num", max_rows=10)) == 3
            assert len(calls) == 1

    asyncio.run(run())


def test_async_source_visit_stops_when_a_timeout_expires():
    _needs("has_source_visit_api")

    async def run() -> None:
        loop = asyncio.get_running_loop()
        async with AsyncEasySession(_INSPECT_SRC) as s:
            calls: list[object] = []
            gate = threading.Event()
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(None) as cm:
                    task = await _start_blocked_visit(s, calls, gate)
                    # The deadline passes only once the callback runs.
                    cm.reschedule(loop.time())
                    await task
            gate.set()
            assert len(await s.source_rows("num", max_rows=10)) == 3
            assert len(calls) == 1

    asyncio.run(run())
