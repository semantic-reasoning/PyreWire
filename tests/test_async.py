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
