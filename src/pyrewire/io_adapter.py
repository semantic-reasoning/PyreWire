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

No exception may leave a callback: ctypes would print it and return 0,
the success code, and wirelog would go on without the rows.
"""

from __future__ import annotations

import ctypes
import threading
from array import array
from collections.abc import Callable, Iterable, Sequence
from typing import Any, Protocol, runtime_checkable

from ._core._libc import libc_free, libc_malloc
from ._core.errors import WirelogIOError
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
    adapter callbacks."""

    __slots__ = ("_ctx",)

    def __init__(self, ctx: IOCtxHandle) -> None:
        self._ctx = ctx

    @property
    def relation_name(self) -> str:
        s = LIB.wirelog_io_ctx_relation_name(self._ctx)
        return s.decode("utf-8", errors="replace") if s else ""

    @property
    def num_cols(self) -> int:
        return int(LIB.wirelog_io_ctx_num_cols(self._ctx))

    def col_type(self, col: int) -> ColumnType:
        return ColumnType(int(LIB.wirelog_io_ctx_col_type(self._ctx, ctypes.c_uint32(col))))

    def param(self, key: str) -> str | None:
        s = LIB.wirelog_io_ctx_param(self._ctx, key.encode("utf-8"))
        return s.decode("utf-8", errors="replace") if s else None

    def intern_string(self, value: str) -> int:
        return int(LIB.wirelog_io_ctx_intern_string(self._ctx, value.encode("utf-8")))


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
        "scheme_bytes",
        "description_bytes",
        "adapter_struct",
        "read_cfunc",
        "validate_cfunc",
        "py_instance",
    )

    def __init__(
        self,
        scheme_bytes: bytes,
        description_bytes: bytes,
        adapter_struct: IOAdapterStruct,
        read_cfunc: Any,
        validate_cfunc: Any,
        py_instance: Any,
    ) -> None:
        self.scheme_bytes = scheme_bytes
        self.description_bytes = description_bytes
        self.adapter_struct = adapter_struct
        self.read_cfunc = read_cfunc
        self.validate_cfunc = validate_cfunc
        self.py_instance = py_instance


_REGISTRY: dict[str, _Registration] = {}
_REGISTRY_LOCK = threading.Lock()


def _read_field_cfunctype() -> Any:
    return IOAdapterStruct._fields_[3][1]


def _validate_field_cfunctype() -> Any:
    return IOAdapterStruct._fields_[4][1]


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
            raise ValueError(f"row {nrows}: {exc}") from exc
        if len(values) != ncols:
            raise ValueError(f"row {nrows}: has {len(values)} cols, expected {ncols}")
        for column, value in enumerate(values):
            try:
                cells.append(check_int64(int(value)))
            except Exception as exc:
                raise ValueError(f"row {nrows}, column {column}: {exc}") from exc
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


def _build_read_cfunc(py_instance: Any) -> Any:
    read_t = _read_field_cfunctype()

    @read_t  # type: ignore[untyped-decorator]
    def _read(
        ctx: Any,
        out_data: Any,
        out_nrows: Any,
        _user_data: Any,
    ) -> int:
        try:
            rows = py_instance.read(IOContext(ctx))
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
        except BaseException:
            return -1

    return _read


def _build_validate_cfunc(py_instance: Any) -> Any:
    validate_t = _validate_field_cfunctype()
    user_validate = getattr(py_instance, "validate", None)

    if user_validate is None:

        @validate_t  # type: ignore[untyped-decorator]
        def _noop(_ctx: Any, _errbuf: Any, _errbuf_len: Any, _user_data: Any) -> int:
            return 0

        return _noop

    @validate_t  # type: ignore[untyped-decorator]
    def _validate(ctx: Any, errbuf: Any, errbuf_len: Any, _user_data: Any) -> int:
        try:
            user_validate(IOContext(ctx))
            return 0
        except BaseException as exc:
            try:
                msg = str(exc).encode("utf-8")
                n = min(len(msg), max(0, int(errbuf_len) - 1))
                if n and errbuf:
                    ctypes.memmove(errbuf, msg[:n], n)
                    ctypes.cast(errbuf, ctypes.POINTER(ctypes.c_char))[n] = b"\x00"
            except Exception:
                pass
            return -1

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
    of the relation is loaded.
    """
    if not scheme:
        raise ValueError("scheme must be non-empty")

    def deco(cls: type) -> type:
        instance = cls()
        scheme_b = scheme.encode("utf-8")
        desc_b = description.encode("utf-8")
        read_fn = _build_read_cfunc(instance)
        val_fn = _build_validate_cfunc(instance)
        adapter = IOAdapterStruct(
            abi_version=WIRELOG_IO_ABI_VERSION,
            scheme=scheme_b,
            description=desc_b,
            read=read_fn,
            validate=val_fn,
            user_data=None,
        )
        rc = LIB.wirelog_io_register_adapter(ctypes.byref(adapter))
        if rc != 0:
            err = LIB.wirelog_io_last_error()
            raise WirelogIOError(
                f"wirelog_io_register_adapter failed for {scheme!r}: "
                f"{err.decode('utf-8', errors='replace') if err else 'unknown error'}"
            )
        with _REGISTRY_LOCK:
            # If a previous registration leaked, drop its keep-alive only
            # after wirelog acknowledges the new one.
            _REGISTRY[scheme] = _Registration(scheme_b, desc_b, adapter, read_fn, val_fn, instance)
        return cls

    return deco


def unregister_adapter(scheme: str) -> None:
    """Release a previously-registered adapter. No-op if `scheme` is
    not in the registry."""
    with _REGISTRY_LOCK:
        if scheme not in _REGISTRY:
            return
        rc = LIB.wirelog_io_unregister_adapter(scheme.encode("utf-8"))
        if rc != 0:
            err = LIB.wirelog_io_last_error()
            raise WirelogIOError(
                f"wirelog_io_unregister_adapter failed for {scheme!r}: "
                f"{err.decode('utf-8', errors='replace') if err else 'unknown error'}"
            )
        del _REGISTRY[scheme]


def registered_schemes() -> list[str]:
    """Snapshot of currently-registered schemes (for tests / debugging)."""
    with _REGISTRY_LOCK:
        return list(_REGISTRY.keys())


__all__ = [
    "IOContext",
    "Adapter",
    "register_adapter",
    "unregister_adapter",
    "registered_schemes",
]
