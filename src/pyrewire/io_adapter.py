# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""`@register_adapter` decorator for wirelog IO adapters (#27).

Lets Python classes serve as the source for `.input Rel(IO="scheme", …)`
directives. The decorator builds a `wirelog_io_adapter_t`, wraps the
user's `read` / `validate` methods in ctypes trampolines, registers the
adapter with wirelog, and keeps every piece of state alive for the
lifetime of the registration (the C side holds pointers; if Python GCs
the trampolines or scheme bytes wirelog calls into freed memory).

The read callback must hand wirelog a malloc'd `int64_t *` buffer
(wirelog calls `free` on it after consuming). PyreWire uses the
shared `libc_malloc` helper so the allocator matches.

No exception may leave a callback: ctypes would report it and return an
undefined value, which wirelog may take for success. A signal handler can
still raise before a callback's `try` starts; `call_c` recovers that.
"""

from __future__ import annotations

import contextlib
import ctypes
import threading
from array import array
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any, Protocol, runtime_checkable

from ._core._libc import libc_free, libc_malloc
from ._core.errors import WirelogInternError, WirelogIOError
from ._core.escapes import c_callback, interrupted, more_urgent
from ._core.lanes import check_int64
from ._ffi import LIB
from ._ffi import _io as _io_ffi  # noqa: F401  -- registers argtypes
from ._ffi._enums import ColumnType
from ._ffi._types import (
    WIRELOG_IO_ABI_VERSION,
    IOAdapterStruct,
    IOCtxHandle,
)

# The callback reports its row count through a `uint32_t`.
_MAX_ROWS = 2**32 - 1


class IOContext:
    """Thin Python wrapper over a `wirelog_io_ctx_t *` for use inside
    adapter callbacks.

    Valid only during the callback that received it. Afterwards wirelog may
    free the context, and every use raises `RuntimeError`.
    """

    __slots__ = ("_ctx", "_released")

    def __init__(self, ctx: IOCtxHandle) -> None:
        self._ctx = ctx
        self._released = False

    def _release(self) -> None:
        # An exception may keep this object, and its text may be formatted
        # long after wirelog has freed the context.
        self._released = True

    def _live(self) -> IOCtxHandle:
        if self._released:
            raise RuntimeError("IOContext used after the callback that received it")
        return self._ctx

    @property
    def relation_name(self) -> str:
        s = LIB.wirelog_io_ctx_relation_name(self._live())
        return s.decode("utf-8", errors="replace") if s else ""

    @property
    def num_cols(self) -> int:
        return int(LIB.wirelog_io_ctx_num_cols(self._live()))

    def col_type(self, col: int) -> ColumnType:
        return ColumnType(int(LIB.wirelog_io_ctx_col_type(self._live(), ctypes.c_uint32(col))))

    def param(self, key: str) -> str | None:
        s = LIB.wirelog_io_ctx_param(self._live(), key.encode("utf-8"))
        return s.decode("utf-8", errors="replace") if s else None

    def intern_string(self, value: str) -> int:
        """Intern `value` into the session's symbol table and return its id.

        Since wirelog 0.74.0 (I/O adapter ABI 3), the returned integer is
        the raw symbol id (`0` is a valid id). When wirelog cannot intern
        the string (for example under a managed-memory budget refusal), it
        returns `-1`, which this method turns into `WirelogInternError`.

        Args:
            value: Symbol text to intern (encoded as UTF-8).

        Returns:
            Non-negative symbol id assigned by wirelog.

        Raises:
            WirelogInternError: wirelog failed to intern `value` (return < 0).
            RuntimeError: Called after the adapter callback has returned.
        """
        rc = int(LIB.wirelog_io_ctx_intern_string(self._live(), value.encode("utf-8")))
        if rc < 0:
            raise WirelogInternError(f"wirelog failed to intern string {value!r} (rc={rc})")
        return rc


@runtime_checkable
class Adapter(Protocol):
    def read(self, ctx: IOContext) -> Iterable[Sequence[int]] | None:
        """Return the rows of the relation `ctx` describes.

        Args:
            ctx: The relation to read; valid only during this call.

        Returns:
            Any iterable of rows, such as a list of lists, a 2-D NumPy array
            or a generator. `None` means no rows. Every row has `ctx.num_cols`
            cells. A cell is converted with `int()`, so a fraction is dropped,
            and must fit in a signed 64-bit integer.

        Raising, or returning anything else, refuses the whole load.
        """
        ...


class _Registration:
    """Holds every piece of state wirelog still references after a
    successful `wirelog_io_register_adapter`. Must outlive the call to
    `wirelog_io_unregister_adapter`."""

    __slots__ = (
        "scheme",
        "scheme_bytes",
        "description_bytes",
        "adapter_struct",
        "read_cfunc",
        "validate_cfunc",
        "py_instance",
    )

    def __init__(
        self,
        scheme: str,
        scheme_bytes: bytes,
        description_bytes: bytes,
        adapter_struct: IOAdapterStruct,
        read_cfunc: Any,
        validate_cfunc: Any,
        py_instance: Any,
    ) -> None:
        self.scheme = scheme
        self.scheme_bytes = scheme_bytes
        self.description_bytes = description_bytes
        self.adapter_struct = adapter_struct
        self.read_cfunc = read_cfunc
        self.validate_cfunc = validate_cfunc
        self.py_instance = py_instance


# Every adapter that wirelog may point to, by `id()`. An adapter is added before
# wirelog gets its address and dropped only after wirelog has forgotten it.
# wirelog's own table says which ones are registered. No lock, because an
# interrupt could leave it held: each step is one dict operation. An interrupt,
# or threads racing on one scheme, can leave an unused adapter here. Do not
# sweep those up: one that is just being registered looks the same.
_REGISTRY: dict[int, _Registration] = {}

# wirelog keeps this many bytes of a scheme, but looks up the whole scheme.
_SCHEME_MAX_BYTES = 63


def _is_registered(registration: _Registration) -> bool:
    """Whether wirelog may still use the adapter struct of `registration`."""
    if len(registration.scheme_bytes) > _SCHEME_MAX_BYTES:
        return True  # wirelog cannot find it, so never drop it
    found = LIB.wirelog_io_find_adapter(registration.scheme_bytes)
    return bool(found) and ctypes.addressof(found.contents) == ctypes.addressof(
        registration.adapter_struct
    )


def _forget_unless_registered(registration: _Registration) -> None:
    if not _is_registered(registration):
        _REGISTRY.pop(id(registration), None)


def _last_error() -> str:
    err = LIB.wirelog_io_last_error()
    return err.decode("utf-8", errors="replace") if err else "unknown error"


def _read_field_cfunctype() -> Any:
    return IOAdapterStruct._fields_[3][1]


def _validate_field_cfunctype() -> Any:
    return IOAdapterStruct._fields_[4][1]


class AdapterFailure:
    """What went wrong in an adapter callback during one C call."""

    __slots__ = ("_error", "_message")

    def __init__(self) -> None:
        self._error: BaseException | None = None
        self._message = ""

    def record(self, message: str, error: BaseException) -> None:
        """Keep `error`, and `message` as the text to raise it with.

        Does nothing when the error already kept is as urgent.
        """
        if more_urgent(self._error, error) is error:
            self._message = message
            self._error = error

    def take_error(self) -> BaseException | None:
        """Return the recorded exception, and forget it."""
        error, self._error = self._error, None
        return error

    def raise_if_set(self) -> None:
        """Raise the recorded failure, if any.

        Raises:
            WirelogIOError: a callback raised; `__cause__` is its exception.
            KeyboardInterrupt: a callback raised it.
            SystemExit: a callback raised it.
        """
        # Taken out and deleted, so no frame in the traceback refers back to
        # the exception.
        error, self._error = self._error, None
        if error is None:
            return
        try:
            if isinstance(error, (KeyboardInterrupt, SystemExit)):
                raise error
            raise WirelogIOError(self._message) from error
        finally:
            del error


# Callbacks run on the thread that made the C call, so each thread has its own
# current failure. Adapters are registered for the whole process.
_ACTIVE = threading.local()


@contextlib.contextmanager
def capture_adapter_failure() -> Iterator[AdapterFailure]:
    """Collect an adapter failure from the C call made in the `with` body.

    Nests, because a callback may load another program.
    """
    outer: AdapterFailure | None = getattr(_ACTIVE, "failure", None)
    failure = AdapterFailure()
    _ACTIVE.failure = failure
    try:
        yield failure
    finally:
        _ACTIVE.failure = outer


def _reason(exc: BaseException) -> str:
    """Return the text of `exc`, or its type name when it has none."""
    try:
        return str(exc) or type(exc).__name__
    except Exception:  # a user-defined __str__
        return type(exc).__name__


def _record_failure(scheme: str, action: str, context: IOContext, exc: BaseException) -> None:
    """Store `exc` for the caller of the C function.

    The text is built here, while `context` is still valid.
    """
    failure: AdapterFailure | None = None
    try:
        failure = getattr(_ACTIVE, "failure", None)
        if failure is None:
            return
        name, reason = type(exc).__name__, _reason(exc)
        detail = name if reason == name else f"{name}: {reason}"
        relation = context.relation_name
        failure.record(
            f"I/O adapter {scheme!r} failed to {action} relation {relation!r}: {detail}", exc
        )
    except BaseException as newer:  # a signal, or a stop from a user `__str__`
        if failure is None:
            raise  # reported by ctypes, and raised by `call_c`
        error = more_urgent(exc, newer)
        failure.record(f"I/O adapter {scheme!r} failed to {action}: {type(error).__name__}", error)


def _pack_rows(rows: Iterable[Any], ncols: int) -> tuple[array[int], int]:
    """Convert adapter rows into one row-major `int64` array.

    Counts the rows it receives, because `len(rows)` may disagree with
    iteration.

    Returns:
        The cells and the number of rows.

    Raises:
        ValueError: a row or a cell cannot be loaded.
    """
    cells = array("q")
    nrows = 0
    for row in rows:
        try:
            values = tuple(row)
        except Exception as exc:
            raise ValueError(f"row {nrows}: {_reason(exc)}") from exc
        if len(values) != ncols:
            raise ValueError(f"row {nrows}: has {len(values)} cols, expected {ncols}")
        for column, value in enumerate(values):
            try:
                cells.append(check_int64(int(value)))
            except Exception as exc:
                raise ValueError(f"row {nrows}, column {column}: {_reason(exc)}") from exc
        nrows += 1
        if nrows > _MAX_ROWS:
            raise ValueError(f"more than {_MAX_ROWS} rows")
    return cells, nrows


def _hand_over(cells: array[int], nrows: int, out_data: Any, out_nrows: Any) -> None:
    """Copy `cells` into a malloc'd buffer that wirelog takes over.

    Raises:
        MemoryError: the buffer could not be allocated.
    """
    nbytes = len(cells) * cells.itemsize
    # `malloc(0)` may return NULL, and wirelog reads a NULL buffer as no rows.
    buf = libc_malloc(max(nbytes, 1))
    if not buf:
        raise MemoryError(f"cannot allocate {nbytes} bytes")
    try:
        ctypes.memmove(buf, cells.buffer_info()[0], nbytes)
        out_nrows[0] = nrows
        out_data[0] = ctypes.cast(buf, ctypes.POINTER(ctypes.c_int64))
    except BaseException:
        if not out_data[0]:  # once set, wirelog frees it, even after a failure
            libc_free(buf)
        raise


def _build_read_cfunc(py_instance: Any, scheme: str = "") -> Any:
    read_t = _read_field_cfunctype()

    @read_t  # type: ignore[untyped-decorator]
    @c_callback
    def _read(
        ctx: Any,
        out_data: Any,
        out_nrows: Any,
        _user_data: Any,
    ) -> int:
        context = IOContext(ctx)
        try:
            if interrupted():
                return -1
            rows = py_instance.read(context)
            # Not `if not rows`: a NumPy array refuses to be a truth value.
            cells, nrows = _pack_rows(
                () if rows is None else rows, int(LIB.wirelog_io_ctx_num_cols(ctx))
            )
            if nrows:
                _hand_over(cells, nrows, out_data, out_nrows)
            else:
                out_nrows[0] = 0
                out_data[0] = ctypes.cast(0, ctypes.POINTER(ctypes.c_int64))
            return 0
        except BaseException as exc:
            _record_failure(scheme, "read", context, exc)
            return -1
        finally:
            context._release()

    return _read


def _build_validate_cfunc(py_instance: Any, scheme: str = "") -> Any:
    validate_t = _validate_field_cfunctype()
    user_validate = getattr(py_instance, "validate", None)

    if user_validate is None:

        @validate_t  # type: ignore[untyped-decorator]
        @c_callback
        def _noop(_ctx: Any, _errbuf: Any, _errbuf_len: Any, _user_data: Any) -> int:
            return 0

        return _noop

    @validate_t  # type: ignore[untyped-decorator]
    @c_callback
    def _validate(ctx: Any, errbuf: Any, errbuf_len: Any, _user_data: Any) -> int:
        context = IOContext(ctx)
        try:
            if interrupted():
                return -1
            user_validate(context)
            return 0
        except BaseException as exc:
            _record_failure(scheme, "validate", context, exc)
            try:
                msg = str(exc).encode("utf-8")
                n = min(len(msg), max(0, int(errbuf_len) - 1))
                if n and errbuf:
                    ctypes.memmove(errbuf, msg[:n], n)
                    ctypes.cast(errbuf, ctypes.POINTER(ctypes.c_char))[n] = b"\x00"
            except Exception:
                pass  # already recorded with its reason
            except BaseException as newer:  # a signal, or a stop from a user `__str__`
                _record_failure(scheme, "validate", context, newer)
            return -1
        finally:
            context._release()

    return _validate


def register_adapter(scheme: str, description: str = "") -> Callable[[type], type]:
    """Decorator: register a class as an adapter for `scheme`.

    The class is instantiated once and reused for every wirelog
    callback. Provide a `read(ctx)` method that returns the rows and,
    optionally, a `validate(ctx) -> None` method that raises on bad
    input.

    `read` returns an iterable of rows with `ctx.num_cols` integer cells
    each, or `None` for no rows. If it raises, or returns a row or a cell
    that cannot be loaded, the load fails with `WirelogIOError` and no row
    of the relation is loaded. The error names the adapter and the relation,
    and its `__cause__` is the exception. `KeyboardInterrupt` and
    `SystemExit` are raised as they are.
    """
    if not scheme:
        raise ValueError("scheme must be non-empty")

    def deco(cls: type) -> type:
        instance = cls()
        scheme_b = scheme.encode("utf-8")
        desc_b = description.encode("utf-8")
        read_fn = _build_read_cfunc(instance, scheme)
        val_fn = _build_validate_cfunc(instance, scheme)
        adapter = IOAdapterStruct(
            abi_version=WIRELOG_IO_ABI_VERSION,
            scheme=scheme_b,
            description=desc_b,
            read=read_fn,
            validate=val_fn,
            user_data=None,
        )
        registration = _Registration(scheme, scheme_b, desc_b, adapter, read_fn, val_fn, instance)
        try:
            _REGISTRY[id(registration)] = registration
            if LIB.wirelog_io_register_adapter(ctypes.byref(adapter)) != 0:
                _REGISTRY.pop(id(registration), None)  # refused for certain
                raise WirelogIOError(
                    f"wirelog_io_register_adapter failed for {scheme!r}: {_last_error()}"
                )
        finally:  # also after an interrupt, when the result is unknown
            _forget_unless_registered(registration)
        return cls

    return deco


def unregister_adapter(scheme: str) -> None:
    """Release a previously-registered adapter. No-op if `scheme` is
    not in the registry."""
    for registration in list(_REGISTRY.values()):
        if registration.scheme != scheme or not _is_registered(registration):
            continue
        try:
            if LIB.wirelog_io_unregister_adapter(registration.scheme_bytes) != 0:
                reason = _last_error()
                if _is_registered(registration):  # else another thread was faster
                    raise WirelogIOError(
                        f"wirelog_io_unregister_adapter failed for {scheme!r}: {reason}"
                    )
        finally:
            _forget_unless_registered(registration)


def registered_schemes() -> list[str]:
    """Snapshot of currently-registered schemes (for tests / debugging)."""
    return [r.scheme for r in list(_REGISTRY.values()) if _is_registered(r)]


__all__ = [
    "IOContext",
    "Adapter",
    "register_adapter",
    "unregister_adapter",
    "registered_schemes",
]
