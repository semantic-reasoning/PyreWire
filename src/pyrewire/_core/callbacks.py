# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Process-wide registry of callback trampolines.

wirelog invokes user callbacks from its own worker threads. Two
hard requirements that this module enforces:

1. **Strong references.** Every `CFUNCTYPE` instance and the Python
   callable it wraps must outlive the period during which wirelog
   might call into it. The module-level `_REGISTRY` plus a strong
   reference held by the owning session keeps this guarantee. Letting
   a trampoline be garbage-collected while wirelog still holds a
   pointer to it segfaults the process.

2. **No exceptions into C.** Python exceptions raised inside a
   callback must not propagate across the FFI boundary. The
   trampolines `try/except BaseException` and stash the error on
   the registry slot. `CallbackHandle.drain()` then re-raises after
   wirelog has returned control to Python. A signal handler can raise
   before the `try` starts; `escapes.call_c` recovers that exception, so
   every C call that runs a trampoline goes through it.

The four trampolines (`_delta_trampoline`, `_tuple_trampoline`,
`_typed_delta_trampoline`, `_source_row_trampoline`) are module-level
singletons. Per-session instances would multiply ctypes overhead and
complicate lifetime management.

`_source_row_trampoline` differs from the other three: it does not
buffer events. wirelog's source visit calls it synchronously on the
caller's thread and needs a `bool` answer per row, so it calls the
slot's `user_fn` directly. On an exception it stores the error, returns
`False` to stop the visit, and refuses to call `user_fn` again.
"""

from __future__ import annotations

import ctypes
import itertools
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .._ffi._types import OnDeltaFn, OnTupleFn, OnTypedTupleFn, SourceRowFn
from .escapes import c_callback, interrupted, more_urgent
from .lanes import decode_typed_row

# Event payloads buffered by the trampolines. The first element is the
# trampoline kind; the rest is the decoded payload.
DeltaEvent = tuple[str, str, tuple[int, ...], int]  # ("delta", rel, row_ids, diff)
TupleEvent = tuple[str, str, tuple[int, ...]]  # ("tuple", rel, row_ids)
# ("typed_delta", rel, decoded_values, diff) - values are typed, not ids
TypedDeltaEvent = tuple[str, str, tuple[object, ...], int]
Event = Any  # union of the above


@dataclass
class _TrampolineState:
    queue: deque[Event] = field(default_factory=deque)
    user_fn: Callable[..., Any] | None = None
    last_error: BaseException | None = None


_REGISTRY: dict[int, _TrampolineState] = {}
# No lock: a signal handler that raises could leave it held.
_TOKENS = itertools.count(1)


# --- module-level trampolines ----------------------------------------------
#
# Every trampoline stores its exceptions on the registry slot so `drain()`
# can re-raise them. Only before the slot is known does one leave the
# trampoline, and then `call_c` raises it.


@OnDeltaFn  # type: ignore[untyped-decorator]
@c_callback
def _delta_trampoline(
    relation: bytes,
    row: ctypes._Pointer[ctypes.c_int64],
    ncols: int,
    diff: int,
    user_data: Any,
) -> None:
    state: _TrampolineState | None = None
    try:
        raw = ctypes.cast(user_data, ctypes.c_void_p).value
        token = int(raw) if raw else 0
        state = _REGISTRY.get(token)
        if state is None:
            return
        rel = relation.decode() if relation else ""
        n = int(ncols)
        values: tuple[int, ...] = tuple(int(row[i]) for i in range(n))
        state.queue.append(("delta", rel, values, int(diff)))
    except BaseException as exc:  # never propagate to C
        if state is None:
            raise  # reported by ctypes, and raised by `call_c`
        state.last_error = more_urgent(state.last_error, exc)


@OnTupleFn  # type: ignore[untyped-decorator]
@c_callback
def _tuple_trampoline(
    relation: bytes,
    row: ctypes._Pointer[ctypes.c_int64],
    ncols: int,
    user_data: Any,
) -> None:
    state: _TrampolineState | None = None
    try:
        raw = ctypes.cast(user_data, ctypes.c_void_p).value
        token = int(raw) if raw else 0
        state = _REGISTRY.get(token)
        if state is None:
            return
        rel = relation.decode() if relation else ""
        n = int(ncols)
        values: tuple[int, ...] = tuple(int(row[i]) for i in range(n))
        state.queue.append(("tuple", rel, values))
    except BaseException as exc:
        if state is None:
            raise  # reported by ctypes, and raised by `call_c`
        state.last_error = more_urgent(state.last_error, exc)


@OnTypedTupleFn  # type: ignore[untyped-decorator]
@c_callback
def _typed_delta_trampoline(
    relation: bytes,
    row: Any,
    diff: int,
    user_data: Any,
) -> None:
    """Typed counterpart of `_delta_trampoline`.

    wirelog refuses to install the UNTYPED delta callback on a program
    whose schema carries a FLOAT column, so this is the only delta path
    available to such a session. The descriptor is borrowed for this call
    only; `decode_typed_row` copies every value out before returning.
    """
    state: _TrampolineState | None = None
    try:
        raw = ctypes.cast(user_data, ctypes.c_void_p).value
        token = int(raw) if raw else 0
        state = _REGISTRY.get(token)
        if state is None or not row:
            return
        rel = relation.decode() if relation else ""
        state.queue.append(("typed_delta", rel, decode_typed_row(row[0]), int(diff)))
    except BaseException as exc:  # never propagate to C
        if state is None:
            raise  # reported by ctypes, and raised by `call_c`
        state.last_error = more_urgent(state.last_error, exc)


@SourceRowFn  # type: ignore[untyped-decorator]
@c_callback
def _source_row_trampoline(
    lanes: ctypes._Pointer[ctypes.c_int64],
    ncols: int,
    user_data: Any,
) -> bool:
    """Row callback of wirelog's source visit calls (#205).

    Copies the borrowed lanes into a tuple and returns
    `bool(user_fn(lanes))`. Any exception, `BaseException` included, is
    stored for `CallbackHandle.drain()` and stops the visit; nothing
    propagates into C. An unknown token, a slot without `user_fn`, or a
    slot that already failed also stops the visit.
    """
    state: _TrampolineState | None = None
    try:
        raw = ctypes.cast(user_data, ctypes.c_void_p).value
        token = int(raw) if raw else 0
        state = _REGISTRY.get(token)
        if state is None or state.user_fn is None or state.last_error is not None:
            return False
        if interrupted():
            return False
        n = int(ncols)
        values: tuple[int, ...] = tuple(int(lanes[i]) for i in range(n))
        return bool(state.user_fn(values))
    except BaseException as exc:  # never propagate to C
        if state is None:
            raise  # reported by ctypes, and raised by `call_c`
        state.last_error = more_urgent(state.last_error, exc)
        return False


# --- public API ------------------------------------------------------------


class CallbackHandle:
    """Owns a registry slot. Pass `.user_data` to wirelog and keep this
    object alive for as long as wirelog might invoke the callback.
    """

    __slots__ = ("kind", "token", "_state", "__weakref__")

    def __init__(self, kind: str, user_fn: Callable[..., Any] | None = None) -> None:
        if kind not in ("delta", "tuple", "typed_delta", "source_row"):
            raise ValueError(f"unknown callback kind: {kind!r}")
        self.kind: str = kind
        self.token: int = next(_TOKENS)
        self._state: _TrampolineState = _TrampolineState(user_fn=user_fn)
        _REGISTRY[self.token] = self._state

    @property
    def user_data(self) -> ctypes.c_void_p:
        """Opaque token to pass to wirelog as `user_data`."""
        return ctypes.c_void_p(self.token)

    @property
    def fn(self) -> Any:
        """The module-level CFUNCTYPE instance matching `kind`."""
        if self.kind == "delta":
            return _delta_trampoline
        if self.kind == "typed_delta":
            return _typed_delta_trampoline
        if self.kind == "source_row":
            return _source_row_trampoline
        return _tuple_trampoline

    def reset(self) -> None:
        """Drop the events and the error that a failed call left behind."""
        self._state.queue.clear()
        self._state.last_error = None

    def take_error(self) -> BaseException | None:
        """Return the exception that a callback stored, and forget it."""
        error, self._state.last_error = self._state.last_error, None
        return error

    def drain(self) -> list[Event]:
        """Pop and return all queued events. If a callback raised, the
        exception is re-raised here after the queue is emptied."""
        events = list(self._state.queue)
        self._state.queue.clear()
        err = self._state.last_error
        if err is not None:
            self._state.last_error = None
            raise err
        return events

    def close(self) -> None:
        """Release the registry slot. Subsequent callback invocations
        with this token become no-ops."""
        _REGISTRY.pop(self.token, None)

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


__all__ = ["CallbackHandle", "DeltaEvent", "TupleEvent", "TypedDeltaEvent", "Event"]
