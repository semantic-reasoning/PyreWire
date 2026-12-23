# Threading

!!! warning
    **wirelog sessions are not thread-safe.** Concurrent calls into
    the same `wirelog_easy_session_t` / `wirelog_session_t` race on
    internal mutable state — even pairs of read-only helpers. This is
    the *single-caller invariant*.

PyreWire's job is to make this invariant easy to honour from Python,
where threading is the default for many libraries.

## What PyreWire does for you

Every session class takes an internal `threading.RLock`. Concurrent
`insert` / `remove` / `intern` / `step` / `snapshot` calls from
multiple Python threads are **serialised** for you — calls queue at
the lock, run one at a time, and never overlap inside wirelog.

```python
import threading
from pyrewire import EasySession

with EasySession(".decl name(s: symbol)\n") as s:
    def worker(name: str) -> None:
        s.insert_sym("name", name)

    threads = [
        threading.Thread(target=worker, args=(f"user_{i}",))
        for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # All 8 names interned exactly once each; no race.
```

The lock belongs to the session. `Program.close()` does not take it.
Closing a program while its sessions are open is still safe: wirelog's
program stays allocated until the last session that uses it is closed.
A session call made after the program was closed raises `ExecError`, and
so may a call that another thread is in at that moment.

## Opting out

If you already manage your own mutual exclusion — or your workload
is single-threaded and you want one less acquire / release per call
— pass `lock=False`:

```python
from pyrewire import EasySession

with EasySession(".decl name(s: symbol)\n", lock=False) as s:
    # YOU are responsible for ensuring no two threads touch `s`
    # concurrently. Misuse here can segfault the process.
    s.insert_sym("name", "alice")
```

`Session(..., lock=False)` has the same opt-out.

A `Session(..., lock=False)` or a `BatchProgram` borrows a `Program`.
wirelog's program is not freed while another thread is still destroying such
a session or executor: a second `close()` of the same object waits until the
first has finished freeing it. This does not make closing from two threads at
once safe in general; with `lock=False` the other steps of `close()` still
need your own locking. An `EasySession` owns its program, so none of this
applies to it.

## Asyncio

[`AsyncEasySession`][pyrewire.asyncio_session.AsyncEasySession],
[`AsyncSession`][pyrewire.asyncio_session.AsyncSession], and
[`AsyncBatchProgram`][pyrewire.asyncio_session.AsyncBatchProgram] give
each instance its own dedicated **single-worker thread pool**. All
FFI calls for one async session originate from the same OS thread,
satisfying the single-caller invariant by construction:

```python
import asyncio
from pyrewire import AsyncEasySession

async def main() -> None:
    async with AsyncEasySession(".decl x(a: int32)\n") as s:
        # Multiple concurrent awaits queue on the per-session thread
        # — never overlap inside wirelog.
        await asyncio.gather(*[s.insert("x", [i]) for i in range(100)])

asyncio.run(main())
```

Multiple async sessions can still run in parallel because each
carries its own dedicated thread:

```python
import asyncio
from pyrewire import AsyncEasySession

async def one() -> None:
    async with AsyncEasySession(".decl x(a: int32)\n") as s:
        await s.insert("x", [1])

async def main() -> None:
    # Independent sessions, independent threads, independent locks.
    await asyncio.gather(one(), one(), one())

asyncio.run(main())
```

## Source visit callbacks

`source_visit` (wirelog >= 0.73.0) runs its callback on the calling
thread and holds the session lock for the whole visit:

- Other threads that use the same session block until the visit
  returns, so a callback that waits on such a thread deadlocks.
- From inside the callback, every mutating, evaluating or closing method
  of the same session raises `SourceQueryBusyError`.
- With `lock=False`, calls from other threads during a visit raise
  `SourceQueryBusyError` as a best-effort check; a race on `close()` can
  still abort the process in C.
- Closing a `Session`'s borrowed `Program` inside the callback is safe:
  the visit completes, later calls on the session raise `ExecError`, and
  wirelog's program is freed when the session is closed.

On `AsyncEasySession` and `AsyncSession`, the callback runs on the
proxy's worker thread instead. A call on the same proxy from inside it
would queue behind the visit, so it raises `SourceQueryBusyError`
instead of deadlocking; calls from other tasks queue and run after the
visit. Cancelling the awaiting task stops the visit before its next
row. `aclose()` waits for the worker without blocking the event loop.

See [Source visit](source-visit.md) for the full contract.

## Source inspection

`source_count`, `source_key_exists`, `source_validate` and
`lookup_symbol` (wirelog >= 0.72.0) take the session lock for one call
each. Proving a symbol absent needs two of them (`source_validate`, then
`lookup_symbol`) with nothing interning in between; with `lock=False`,
keep other threads off the session across both. Inside a visit callback
on the same session, all four raise `SourceQueryBusyError`. See
[Source inspection](source-inspection.md).

## Signals and Ctrl-C

Python runs signal handlers on the main thread, between two bytecodes. While
wirelog's C code runs there, a handler has to wait for the next callback or for
the end of the call. If the handler raises, as the default one for Ctrl-C does,
PyreWire raises that exception when the C call returns.

- The call does not stop at once. No visitor or adapter method starts after the
  interrupt, but `step()` and `snapshot()` first finish in C.
- If several exceptions arrive during one call, a request to stop, such as
  `KeyboardInterrupt` or `SystemExit`, is raised before any other.
- Calls on other threads, which includes the async proxies, are not
  interrupted.
- The session's lock is released, so other threads can go on using the
  session. The exception is a debugger, tracer, profiler or coverage tool
  that runs Python code for each line or call: Ctrl-C can then still leave
  the lock held. The same holds under gevent and eventlet, whose locks are
  written in Python.

What is left after an interrupted call:

| Call | State |
|---|---|
| `step()`, `step_typed()` | The session can still be used, but the delta of that step is lost: the next `step()` returns only later changes. If the signal came before the step started, the step did not run, and the caller cannot tell the two apart. To get the full state, build a new session. |
| `snapshot()` and its variants | Nothing is lost. Call it again. |
| `source_visit()`, `source_rows()` | Nothing is lost. Rows that the visitor already received are passed again when you repeat the visit. |
| `BatchProgram.evaluate()`, `load_input_files()` with an I/O adapter | Close the program and create a new one. |
| Creating a `Program`, a session or a `BatchProgram`, and `evaluate()` without an I/O adapter | The new object is freed. Try again. |
| `close()` | The object behaves as closed. Call `close()` again to finish the cleanup. |
| `register_adapter()`, `unregister_adapter()` | The adapter is either registered or not; `registered_schemes()` tells which. To register it again, call `unregister_adapter()` first; that does nothing if it is not registered. |

During these calls on the main thread, PyreWire replaces `sys.unraisablehook`.
Reports from any thread that have nothing to do with the call, such as an
exception in a `__del__` method, reach your own hook when the call returns.
