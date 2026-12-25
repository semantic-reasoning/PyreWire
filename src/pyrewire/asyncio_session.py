# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Asyncio-friendly proxies around the synchronous wirelog session APIs (#29).

wirelog sessions are not thread-safe; running every call from one
dedicated worker thread satisfies wirelog's "no concurrent calls on
the same session" invariant while letting an asyncio event loop
`await` session operations.

Each async wrapper owns a `ThreadPoolExecutor(max_workers=1)`. The
underlying synchronous session is constructed on that executor's
thread so every `LIB.*` call wirelog sees comes from the same OS
thread — no explicit lock is needed beyond what the single-worker
pool already enforces.

Multiple async sessions can run in parallel because each carries its
own dedicated thread.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any

from ._core.errors import SourceQueryBusyError
from ._ffi._enums import SourceQueryStatus
from .batch import BatchProgram, Result
from .program import Program
from .session import EasySession, Session, SourceRowVisitor, SourceVisitResult

# The proxies mirror a subset of the synchronous classes; `step` /
# `snapshot` on AsyncEasySession and the delta callbacks are not
# mirrored. The host source calls are: `source_visit` (#217), and
# `source_rows`, `source_count`, `source_key_exists`, `source_validate`
# and `lookup_symbol` (#208), which run on the worker thread like every
# other call.


class _VisitFrame:
    """One running `source_visit` on a proxy, as seen by its callback."""

    __slots__ = ("proxy", "relation", "active")

    def __init__(self, proxy: _AsyncProxyBase, relation: str) -> None:
        self.proxy = proxy
        self.relation = relation
        self.active = True


# The visits whose callback the current code runs inside. It is set on
# the worker thread around the sync visit and travels with the context
# into whatever the callback starts: `run_coroutine_threadsafe` tasks,
# `asyncio.run` on the worker, `call_soon_threadsafe` callbacks. A frame
# goes inactive when its visit returns, so a task started from the
# callback is not refused once the visit is over.
_VISITING: contextvars.ContextVar[tuple[_VisitFrame, ...]] = contextvars.ContextVar(
    "pyrewire_async_visiting", default=()
)


class _AsyncProxyBase:
    """Run every call on a dedicated single-worker executor."""

    __slots__ = ("_pool", "_closed", "_shutdown", "_worker")

    def __init__(self) -> None:
        # The worker's thread id, recorded by the pool's initializer. The
        # initializer closes over this box, not over `self`: the worker
        # thread keeps its initializer alive, and a reference to the
        # proxy would keep an unclosed proxy, its pool and its session
        # from ever being collected.
        worker: list[int] = []
        self._worker = worker
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="pyrewire-async",
            initializer=lambda: worker.append(threading.get_ident()),
        )
        self._closed: bool = False
        self._shutdown: asyncio.Future[None] | None = None

    def _refuse_reentry(self, op: str, *, closing: bool = False) -> None:
        """Refuse a call made from inside this proxy's own visit callback.

        The callback runs on the proxy's only worker thread, so a call
        queued from there would wait behind the visit that is waiting
        for it. Refusing before anything is queued turns that deadlock
        into an immediate `SourceQueryBusyError`.
        """
        if self._closed and not closing:
            return  # the closed pool reports it
        relation: str | None = None
        for frame in _VISITING.get():
            if frame.proxy is self and frame.active:
                relation = frame.relation
                break
        if relation is None and threading.get_ident() in self._worker:
            relation = ""
        if relation is None:
            return
        raise SourceQueryBusyError(
            f"{type(self).__name__}.{op} is not allowed from inside this proxy's "
            f"source_visit callback (relation {relation!r}): the callback runs on "
            f"the proxy's only worker thread, so waiting for this call would "
            f"deadlock. Call it after source_visit returns.",
            status=SourceQueryStatus.BUSY,
            relation=relation,
            visited=0,
            max_rows=None,
        )

    async def _submit(
        self,
        job: Callable[[], Any],
        *,
        op: str,
        context: contextvars.Context | None = None,
    ) -> Any:
        self._refuse_reentry(op)
        loop = asyncio.get_running_loop()
        runner: Callable[[], Any] = job if context is None else (lambda: context.run(job))
        return await loop.run_in_executor(self._pool, runner)

    async def _call(self, fn: Any, /, *args: Any, **kw: Any) -> Any:
        return await self._submit(lambda: fn(*args, **kw), op=getattr(fn, "__name__", "call"))

    async def _source_visit(
        self,
        inner: EasySession | Session,
        relation: str,
        visit: SourceRowVisitor,
        max_rows: int,
    ) -> SourceVisitResult:
        frame = _VisitFrame(self, relation)
        # Set once the awaiting coroutine is done, normally or not. A
        # cancelled await cannot stop the job already running on the
        # worker, so the visit stops itself at the next row instead.
        stop = threading.Event()

        def guarded(row: tuple[object, ...]) -> object:
            if stop.is_set():
                return False
            return visit(row)

        def job() -> SourceVisitResult:
            token = _VISITING.set(_VISITING.get() + (frame,))
            try:
                return inner.source_visit(relation, guarded, max_rows=max_rows)
            finally:
                frame.active = False
                _VISITING.reset(token)

        # Run in a copy of the caller's context, as asyncio.to_thread
        # does, so nested visits across proxies accumulate frames.
        try:
            result: SourceVisitResult = await self._submit(
                job, op="source_visit", context=contextvars.copy_context()
            )
        finally:
            stop.set()
        return result

    async def aclose(self) -> None:
        if self._shutdown is None or not self._shutdown.done():
            # Even while another aclose() runs: from inside a visit
            # callback, waiting for a shutdown that waits for that visit
            # would deadlock.
            self._refuse_reentry("aclose", closing=True)
        if self._shutdown is None:
            self._closed = True
            # Wait for the worker off the loop thread: a job still
            # running may need the event loop to finish (#217).
            self._shutdown = asyncio.get_running_loop().run_in_executor(None, self._pool.shutdown)
        # Shielded, so a cancelled aclose() leaves the shutdown running
        # and a later aclose() still waits for it.
        await asyncio.shield(self._shutdown)


class AsyncEasySession(_AsyncProxyBase):
    """Async proxy around `EasySession`. Use as `async with`.

    Currently exposes `intern` / `insert` / `remove` / `insert_sym` /
    `remove_sym` / `preview_inline_facts` / `insert_with_dedupe`, and
    the host source calls `source_visit` (#217) and `source_rows` /
    `source_count` / `source_key_exists` / `source_validate` /
    `lookup_symbol` (#208).
    `step` / `snapshot` will be added in lockstep with the synchronous
    `EasySession` methods (#10 / #11).
    """

    def __init__(self, dl_src: str, **kw: Any) -> None:
        super().__init__()
        self._dl_src = dl_src
        self._init_kw = kw
        self._inner: EasySession | None = None

    async def __aenter__(self) -> AsyncEasySession:
        self._inner = await self._call(EasySession, self._dl_src, **self._init_kw)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._inner is not None:
            await self._call(self._inner.close)
        await self.aclose()

    def _need_inner(self) -> EasySession:
        if self._inner is None:
            raise RuntimeError("AsyncEasySession used outside `async with`; call __aenter__")
        return self._inner

    async def intern(self, value: str) -> int:
        return int(await self._call(self._need_inner().intern, value))

    async def insert(self, relation: str, row: Sequence[Any]) -> None:
        await self._call(self._need_inner().insert, relation, row)

    async def remove(self, relation: str, row: Sequence[Any]) -> None:
        await self._call(self._need_inner().remove, relation, row)

    async def insert_sym(self, relation: str, *symbols: str) -> None:
        await self._call(self._need_inner().insert_sym, relation, *symbols)

    async def remove_sym(self, relation: str, *symbols: str) -> None:
        await self._call(self._need_inner().remove_sym, relation, *symbols)

    async def preview_inline_facts(self, relation: str) -> list[tuple[Any, ...]]:
        rows = await self._call(self._need_inner().preview_inline_facts, relation)
        return list(rows)

    async def insert_with_dedupe(self, relation: str, row: Sequence[Any]) -> bool:
        return bool(await self._call(self._need_inner().insert_with_dedupe, relation, row))

    async def source_visit(
        self, relation: str, visit: SourceRowVisitor, *, max_rows: int
    ) -> SourceVisitResult:
        """Async `EasySession.source_visit`: pass each host source row to `visit`.

        Same contract as the sync method: only ``False`` stops the
        visit, `SourceQueryWorkLimitError` carries ``exc.visited``, and
        an exception raised by `visit` (``BaseException`` included)
        propagates from this call.

        `visit` is a plain function, not a coroutine. It runs on this
        proxy's worker thread, not on the event loop, so it must not
        touch loop-bound objects except through
        ``loop.call_soon_threadsafe`` or
        ``asyncio.run_coroutine_threadsafe``. Other proxies stay usable
        from `visit` that way; bound every wait (``.result(timeout)``).
        Calling this proxy from inside `visit` raises
        `SourceQueryBusyError` instead of deadlocking, because the call
        would queue behind the visit. Calls from other tasks during the
        visit are not refused: they queue and run after it.

        Cancelling the awaiting task (or an expiring ``asyncio.timeout``)
        cannot interrupt a callback that is already running; the visit
        stops before the next row instead, and its late result or
        exception is dropped. Side effects `visit` already had stay.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            visit: Row callback, run on the worker thread.
            max_rows: Maximum number of rows to visit (required).

        Returns:
            How many rows were visited and whether the visit completed.

        Raises:
            SourceQueryBusyError: Called from inside a visit callback of
                this proxy.
            RuntimeError: Used outside ``async with``, or after the
                proxy was closed.
            Exception: Everything the sync `EasySession.source_visit` raises.
        """
        return await self._source_visit(self._need_inner(), relation, visit, max_rows)

    async def source_rows(self, relation: str, *, max_rows: int) -> list[tuple[object, ...]]:
        """Async `EasySession.source_rows`."""
        rows = await self._call(self._need_inner().source_rows, relation, max_rows=max_rows)
        return list(rows)

    async def source_count(self, relation: str, row: Sequence[object], *, max_rows: int) -> int:
        """Async `EasySession.source_count`."""
        return int(
            await self._call(self._need_inner().source_count, relation, row, max_rows=max_rows)
        )

    async def source_key_exists(self, relation: str, key: object, *, max_rows: int) -> bool:
        """Async `EasySession.source_key_exists`."""
        return bool(
            await self._call(self._need_inner().source_key_exists, relation, key, max_rows=max_rows)
        )

    async def source_validate(self, relation: str, ncols: int | None = None) -> None:
        """Async `EasySession.source_validate`."""
        await self._call(self._need_inner().source_validate, relation, ncols)

    async def lookup_symbol(self, text: str) -> int | None:
        """Async `EasySession.lookup_symbol`."""
        found = await self._call(self._need_inner().lookup_symbol, text)
        return None if found is None else int(found)

    async def symbol_text(self, sym_id: int) -> str | None:
        """Async `EasySession.symbol_text`."""
        res = await self._call(self._need_inner().symbol_text, sym_id)
        return None if res is None else str(res)


class AsyncSession(_AsyncProxyBase):
    """Async proxy around the advanced `Session`. Pass an already-parsed
    `Program`; it is borrowed as in the sync class, so close the proxy
    before the program.

    Mirrors the host source calls `source_visit` (#217) and
    `source_rows` / `source_count` / `source_key_exists` /
    `source_validate` / `lookup_symbol` (#208).
    """

    def __init__(self, program: Program, **session_kw: Any) -> None:
        super().__init__()
        self._program = program
        self._session_kw = session_kw
        self._inner: Session | None = None

    async def __aenter__(self) -> AsyncSession:
        self._inner = await self._call(Session, self._program, **self._session_kw)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._inner is not None:
            await self._call(self._inner.close)
        await self.aclose()

    def _need_inner(self) -> Session:
        if self._inner is None:
            raise RuntimeError("AsyncSession used outside `async with`; call __aenter__")
        return self._inner

    async def insert(self, relation: str, rows: Sequence[Sequence[int]]) -> None:
        await self._call(self._need_inner().insert, relation, rows)

    async def remove(self, relation: str, rows: Sequence[Sequence[int]]) -> None:
        await self._call(self._need_inner().remove, relation, rows)

    async def insert_batch(self, relation: str, rows: Any) -> None:
        await self._call(self._need_inner().insert_batch, relation, rows)

    async def remove_batch(self, relation: str, rows: Any) -> None:
        await self._call(self._need_inner().remove_batch, relation, rows)

    async def step(self) -> list[tuple[str, tuple[int, ...], int]]:
        rows = await self._call(self._need_inner().step)
        return list(rows)

    async def snapshot(self) -> list[tuple[str, tuple[int, ...]]]:
        rows = await self._call(self._need_inner().snapshot)
        return list(rows)

    async def preview_inline_facts(self, relation: str) -> list[tuple[Any, ...]]:
        rows = await self._call(self._need_inner().preview_inline_facts, relation)
        return list(rows)

    async def source_visit(
        self, relation: str, visit: SourceRowVisitor, *, max_rows: int
    ) -> SourceVisitResult:
        """Async `Session.source_visit`: pass each host source row to `visit`.

        Same contract as the sync method: only ``False`` stops the
        visit, `SourceQueryWorkLimitError` carries ``exc.visited``, and
        an exception raised by `visit` (``BaseException`` included)
        propagates from this call.

        `visit` is a plain function, not a coroutine. It runs on this
        proxy's worker thread, not on the event loop, so it must not
        touch loop-bound objects except through
        ``loop.call_soon_threadsafe`` or
        ``asyncio.run_coroutine_threadsafe``. Other proxies stay usable
        from `visit` that way; bound every wait (``.result(timeout)``).
        Calling this proxy from inside `visit` raises
        `SourceQueryBusyError` instead of deadlocking, because the call
        would queue behind the visit. Calls from other tasks during the
        visit are not refused: they queue and run after it.

        Cancelling the awaiting task (or an expiring ``asyncio.timeout``)
        cannot interrupt a callback that is already running; the visit
        stops before the next row instead, and its late result or
        exception is dropped. Side effects `visit` already had stay.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            visit: Row callback, run on the worker thread.
            max_rows: Maximum number of rows to visit (required).

        Returns:
            How many rows were visited and whether the visit completed.

        Raises:
            SourceQueryBusyError: Called from inside a visit callback of
                this proxy.
            RuntimeError: Used outside ``async with``, or after the
                proxy was closed.
            Exception: Everything the sync `Session.source_visit` raises.
        """
        return await self._source_visit(self._need_inner(), relation, visit, max_rows)

    async def source_rows(self, relation: str, *, max_rows: int) -> list[tuple[object, ...]]:
        """Async `Session.source_rows`."""
        rows = await self._call(self._need_inner().source_rows, relation, max_rows=max_rows)
        return list(rows)

    async def source_count(self, relation: str, row: Sequence[object], *, max_rows: int) -> int:
        """Async `Session.source_count`."""
        return int(
            await self._call(self._need_inner().source_count, relation, row, max_rows=max_rows)
        )

    async def source_key_exists(self, relation: str, key: object, *, max_rows: int) -> bool:
        """Async `Session.source_key_exists`."""
        return bool(
            await self._call(self._need_inner().source_key_exists, relation, key, max_rows=max_rows)
        )

    async def source_validate(self, relation: str, ncols: int | None = None) -> None:
        """Async `Session.source_validate`."""
        await self._call(self._need_inner().source_validate, relation, ncols)

    async def lookup_symbol(self, text: str) -> int | None:
        """Async `Session.lookup_symbol`."""
        found = await self._call(self._need_inner().lookup_symbol, text)
        return None if found is None else int(found)

    async def symbol_text(self, sym_id: int) -> str | None:
        """Async `Session.symbol_text`."""
        res = await self._call(self._need_inner().symbol_text, sym_id)
        return None if res is None else str(res)


class AsyncBatchProgram(_AsyncProxyBase):
    """Async proxy around `BatchProgram`."""

    def __init__(self, src: str | None = None, *, file: str | Path | None = None) -> None:
        super().__init__()
        if (src is None) == (file is None):
            raise ValueError("AsyncBatchProgram: pass exactly one of src=/file=")
        self._src = src
        self._file = file
        self._inner: BatchProgram | None = None

    async def __aenter__(self) -> AsyncBatchProgram:
        if self._src is not None:
            self._inner = await self._call(BatchProgram.from_string, self._src)
        else:
            assert self._file is not None
            self._inner = await self._call(BatchProgram.from_file, self._file)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._inner is not None:
            await self._call(self._inner.close)
        await self.aclose()

    def _need_inner(self) -> BatchProgram:
        if self._inner is None:
            raise RuntimeError("AsyncBatchProgram used outside `async with`; call __aenter__")
        return self._inner

    async def optimize(self) -> None:
        await self._call(self._need_inner().optimize)

    async def load_all_facts(self) -> None:
        await self._call(self._need_inner().load_all_facts)

    async def load_input_files(self) -> None:
        await self._call(self._need_inner().load_input_files)

    async def evaluate(self) -> Result:
        return await self._call(self._need_inner().evaluate)  # type: ignore[no-any-return]


__all__ = ["AsyncEasySession", "AsyncSession", "AsyncBatchProgram"]
