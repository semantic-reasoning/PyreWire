# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""High-level session wrappers over wirelog's facade APIs.

`EasySession` (#9) wraps `wirelog_easy_*`. `Session` (#21) wraps the
advanced `wirelog_session_*` API: caller-owned program, backend
selection, batched insert / remove, step, snapshot, delta callbacks,
and a reference that keeps the borrowed program from being collected.

Delta-mode machinery (`step` / `deltas` / `set_delta_callback`) on
`EasySession` is added in #10; query-mode `snapshot` lands in #11;
`make_compound` (advanced) in #23.

`source_visit` / `source_rows` (#205) wrap wirelog's host source visit
(wirelog >= 0.73.0) on both classes. While a visit callback runs, wirelog
reserves the session; every mutating or evaluating method here calls
`_refuse_during_source_visit` first so a same-thread re-entry (which the
reentrant session lock would let through) never reaches the C call that
would refuse it or, for close, abort the process.
"""

from __future__ import annotations

import ctypes
import operator
import threading
import weakref
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import Enum
from typing import Any

from ._core.callbacks import CallbackHandle
from ._core.errors import (
    ExecError,
    SourceQueryBusyError,
    TypedRowError,
    WirelogInternError,
    WirelogModeError,
    WirelogVersionError,
    check,
    raise_for_source_status,
)
from ._core.escapes import call_c
from ._core.intern import InternTable
from ._core.lanes import INT64_MAX, INT64_MIN, LaneInput, LaneValue, check_int64, encode_lane
from ._core.locks import SignalSafeRLock
from ._ffi import LIB
from ._ffi import _advanced as _advanced_ffi  # noqa: F401  -- registers argtypes
from ._ffi import _easy as _easy_ffi  # noqa: F401  -- registers argtypes
from ._ffi import _source as _source_ffi  # noqa: F401  -- registers argtypes
from ._ffi._advanced import has_typed_row_api
from ._ffi._enums import (
    BackendKind,
    ColumnType,
    CompoundKind,
    SourceQueryStatus,
    TypedErrorCode,
)
from ._ffi._owned import OwnedEasySession, OwnedSession
from ._ffi._source import (
    SOURCE_INSPECTION_MIN_WIRELOG,
    SOURCE_VISIT_MIN_WIRELOG,
    SYMBOL_TEXT_MIN_WIRELOG,
    has_source_inspection_api,
    has_source_visit_api,
    has_symbol_text_api,
)
from ._ffi._types import (
    EASY_OPEN_OPTS_SIZE,
    TYPED_ERROR_MESSAGE_CAPACITY,
    TYPED_ERROR_NO_INDEX,
    TYPED_ERROR_STRUCT_SIZE,
    TYPED_ROW_ABI_VERSION,
    TYPED_ROW_STRUCT_SIZE,
    CompoundArgStruct,
    EasyOpenOptsStruct,
    EasySessionHandle,
    OnDeltaFn,
    OnTypedTupleFn,
    SessionHandle,
    TypedErrorStruct,
    TypedRowStruct,
)
from .compound import Compound, CompoundArg
from .program import Program, Schema, _validate_symbol_id

try:  # NumPy is an optional dependency for the zero-copy path (#22).
    import numpy as _np
except ImportError:  # pragma: no cover - exercised via monkeypatch
    _np = None  # type: ignore[assignment]

Value = int | str | bool | float
Row = Sequence[Value]

# The typed path's own vocabulary. `Row` admits `str` because
# `EasySession.insert` auto-interns it; the typed path has no
# forward-intern entry point and rejects `str` by design, while accepting
# anything integer-like or float-like that `Row` does not name. Declaring
# `Row` there would let mypy wave through the one input that always
# raises and reject the NumPy scalars that work.
TypedRow = Sequence[LaneInput]


class _Mode(Enum):
    """Tracks which evaluation mode the session has entered. The
    transition is one-way per session: once in INCREMENTAL or QUERY,
    the other mode raises `WirelogModeError`. Used by #10 and #11; the
    lifecycle class in this issue installs the field so subclasses /
    sibling methods can read/write it consistently."""

    UNSET = 0
    INCREMENTAL = 1
    QUERY = 2


def _make_compound_call(
    fn: Any,
    handle: Any,
    functor: str,
    args: Sequence[CompoundArg],
    serialize_cm: Any,
) -> int:
    """Shared core of `make_compound` for both session classes.

    Builds the `wirelog_compound_arg_t[]` array, invokes `fn` under the
    given serialise context, and returns the raw `uint64_t` handle.
    Raises `WirelogError` (subclass) on a non-OK rc, and whatever
    `CompoundArg.to_struct` raises for a refused argument, before `fn`
    is called.
    """
    n = len(args)
    arr_t = CompoundArgStruct * max(n, 1)
    if n:
        arr = arr_t(*(a.to_struct() for a in args))
    else:
        arr = arr_t()
    out = ctypes.c_uint64(0)
    with serialize_cm:
        rc = fn(
            handle,
            functor.encode("utf-8"),
            ctypes.c_uint32(n),
            arr,
            ctypes.byref(out),
        )
    check(rc)
    if out.value == 0:
        raise ExecError(f"make_compound returned NULL handle for {functor}/{n}")
    return int(out.value)


@dataclass(frozen=True, slots=True)
class SourceVisitResult:
    """Outcome of a successful `source_visit` call.

    Attributes:
        visited: Number of times the callback was called.
        complete: True when every host source row was passed to the
            callback; False when the callback stopped the visit by
            returning ``False``.
    """

    visited: int
    complete: bool


_UINT64_MAX = 2**64 - 1

SourceRowVisitor = Callable[[tuple[object, ...]], object]


def _validate_max_rows(max_rows: object) -> int:
    """Return `max_rows` as an int in ``0 .. 2**64 - 1``.

    ``bool`` is rejected even though it is an ``int`` subclass, because
    ``max_rows=True`` is almost certainly a mistake.
    """
    if isinstance(max_rows, bool):
        raise TypeError("max_rows must be an int, not bool")
    try:
        bound = operator.index(max_rows)  # type: ignore[arg-type]
    except TypeError:
        raise TypeError(f"max_rows must be an int, not {type(max_rows).__name__}") from None
    if not 0 <= bound <= _UINT64_MAX:
        raise ValueError(f"max_rows must be between 0 and 2**64 - 1, got {bound}")
    return int(bound)


def _encode_relation(relation: str) -> bytes:
    """Encode a relation name for C, refusing embedded NUL bytes.

    C would read ``"e\x00x"`` as ``"e"`` and silently visit another
    relation.
    """
    if "\x00" in relation:
        raise ValueError(f"relation name contains a NUL character: {relation!r}")
    return relation.encode("utf-8")


def _require_source_visit_api(method: str) -> None:
    if not has_source_visit_api():
        raise WirelogVersionError(
            f"{method} requires libwirelog with the source visit entry points "
            f"(wirelog >= {SOURCE_VISIT_MIN_WIRELOG}); the loaded engine does not export them. "
            f"Install a compatible libwirelog or set WIRELOG_LIB to one."
        )


def _refuse_during_source_visit(session: Any, op: str) -> None:
    """Raise `SourceQueryBusyError` if `op` would re-enter a running visit.

    Same thread: always refused, because the session lock is reentrant.
    Another thread: refused only when the session has no lock
    (``lock=False``), as a best-effort check; with the lock, that thread
    simply waits for the visit to finish.
    """
    owner = session._source_visit_owner
    if owner is None:
        return
    if owner == threading.get_ident() or session._lock is None:
        relation = session._source_visit_relation or ""
        raise SourceQueryBusyError(
            f"{type(session).__name__}.{op} is not allowed while a source visit "
            f"of {relation!r} is running on this session; wirelog reserves the "
            f"session until the visit returns (closing it there would abort the "
            f"process). Call it after source_visit returns.",
            status=SourceQueryStatus.BUSY,
            relation=relation,
            visited=0,
            max_rows=None,
        )


def _run_source_visit(
    session: Any,
    c_fn: Any,
    relation: str,
    relation_b: bytes,
    ncols: int,
    max_rows: int,
    decode: Callable[[tuple[int, ...]], tuple[object, ...]],
    visit: SourceRowVisitor,
) -> SourceVisitResult:
    """Shared core of `source_visit` for both session classes.

    The user callback gets the decoded row; only a result that ``is
    False`` stops the visit. A callback exception stops the visit and is
    re-raised here after C returns, ahead of the status.
    """

    def row_fn(ids: tuple[int, ...]) -> bool:
        return visit(decode(ids)) is not False

    cb = CallbackHandle("source_row", row_fn)
    visited = ctypes.c_uint64(0)
    complete = ctypes.c_bool(False)
    try:
        with session._serialize():
            session._source_visit_owner = threading.get_ident()
            session._source_visit_relation = relation
            try:
                status = call_c(
                    c_fn,
                    session._handle,
                    relation_b,
                    ctypes.c_uint32(ncols),
                    ctypes.c_uint64(max_rows),
                    cb.fn,
                    cb.user_data,
                    ctypes.byref(visited),
                    ctypes.byref(complete),
                    stored=cb.take_error,
                )
            finally:
                session._source_visit_owner = None
                session._source_visit_relation = None
        cb.drain()
    finally:
        cb.close()
    raise_for_source_status(
        int(status), relation=relation, visited=int(visited.value), max_rows=max_rows
    )
    return SourceVisitResult(visited=int(visited.value), complete=bool(complete.value))


# --- host source inspection helpers (#208) ----------------------------------

_UINT32_MAX = 2**32 - 1

_SYMBOL_SHOWN_CHARS = 32


@dataclass(frozen=True)
class _ProbeContext:
    """The inspection call a probe value is encoded for.

    A symbol lookup that fails while encoding the value, and the
    relation check that replaces the query when a symbol was never
    interned, are reported under this call's name, relation and row
    bound.
    """

    operation: str
    relation: str
    max_rows: int


# Encodes one probe value to an int64 lane, or returns None for a str the
# session has never interned: it has no id yet, so no row holds that id in
# a symbol column. (On an int64 column a str stands for its id, as in
# `insert`; see the `source_count` docstring.)
_ProbeEncoder = Callable[[object, _ProbeContext], "int | None"]


def _short_symbol(text: str) -> str:
    """Return ``repr(text)``, cut to its first 32 characters plus ``...``.

    The text is cut before ``repr`` so an escape sequence is never split.
    """
    if len(text) > _SYMBOL_SHOWN_CHARS:
        return repr(text[:_SYMBOL_SHOWN_CHARS]) + "..."
    return repr(text)


def _require_source_inspection_api(method: str) -> None:
    if not has_source_inspection_api():
        raise WirelogVersionError(
            f"{method} requires libwirelog with the source inspection entry points "
            f"(wirelog >= {SOURCE_INSPECTION_MIN_WIRELOG}); the loaded engine does not "
            f"export them. "
            f"Install a compatible libwirelog or set WIRELOG_LIB to one."
        )


def _source_query_width(schema: Schema | None) -> int:
    """Return the width to pass to a C source query for `schema`.

    The declared width when it is non-zero, else 1. wirelog rejects a
    width of 0 as INVALID_ARGUMENT before it looks the relation up,
    which would hide the real answer. With a non-zero width, an
    undeclared name answers UNKNOWN_RELATION and a declared zero-width
    relation (``.decl z()``) answers UNSUPPORTED.

    Args:
        schema: The relation's declared schema, or ``None`` when the
            name is not declared.

    Returns:
        A width in ``1 .. 2**32 - 1``.
    """
    width = len(schema.columns) if schema is not None else 0
    return width or 1


def _validate_ncols(ncols: object) -> int:
    """Return `ncols` as an int in ``1 .. 2**32 - 1``; ``bool`` is rejected."""
    if isinstance(ncols, bool):
        raise TypeError("ncols must be an int, not bool")
    try:
        width = operator.index(ncols)  # type: ignore[arg-type]
    except TypeError:
        raise TypeError(f"ncols must be an int, not {type(ncols).__name__}") from None
    if not 1 <= width <= _UINT32_MAX:
        raise ValueError(f"ncols must be between 1 and 2**32 - 1, got {width}")
    return int(width)


def _check_array_range(arr: Any) -> None:
    """Refuse an array holding a value that `astype(int64)` would change.

    Among numeric arrays only float, complex and 64-bit unsigned ones can
    hold one. NaN and the infinities survive `min` / `max`, so looking at
    those two is enough.
    """
    kind, size = arr.dtype.kind, arr.dtype.itemsize
    if not arr.size or not (kind in "fc" or (kind == "u" and size == 8)):
        return
    if kind == "c":  # `astype` keeps the real part
        arr = arr.real
    for bound in (arr.min(), arr.max()):
        if not _np.isfinite(bound):
            raise ValueError(f"value {bound} does not fit in a signed 64-bit lane")
        check_int64(int(bound))


def _probe_values(row: object) -> list[object]:
    """Materialise a probe row, refusing a bare string and an empty row."""
    if isinstance(row, (str, bytes, bytearray)):
        raise TypeError(
            f"row must be a sequence of values, not {type(row).__name__}; "
            f"wrap a single value as [value]"
        )
    values: list[object] = list(row)  # type: ignore[call-overload]
    if not values:
        raise ValueError("row must not be empty")
    _validate_ncols(len(values))
    return values


def _source_fn(session: Any, name: str) -> Any:
    return getattr(LIB, session._SOURCE_PREFIX + name)


def _source_lookup(session: Any, text: str, context: _ProbeContext | None = None) -> int | None:
    """Call ``*_lookup_symbol``; the caller holds `session._serialize()`.

    A non-OK status is reported as a failure of `lookup_symbol` itself
    when `context` is None, else as a failure of ``context.operation``
    on ``context.relation`` while looking up `text`.
    """
    try:
        text_b = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"symbol is not valid UTF-8 text: {text!r}") from exc
    if b"\x00" in text_b:
        raise ValueError(f"symbol contains a NUL character: {text!r}")
    out_id = ctypes.c_int64(-1)
    found = ctypes.c_bool(False)
    status = _source_fn(session, "lookup_symbol")(
        session._handle, text_b, ctypes.byref(out_id), ctypes.byref(found)
    )
    if context is None:
        raise_for_source_status(
            int(status), relation="", visited=0, max_rows=None, operation="lookup_symbol"
        )
    else:
        raise_for_source_status(
            int(status),
            relation=context.relation,
            visited=0,
            max_rows=context.max_rows,
            operation=context.operation,
            detail=f"while looking up symbol {_short_symbol(text)}",
        )
    return int(out_id.value) if found.value else None


def _source_validate_call(
    session: Any,
    relation: str,
    relation_b: bytes,
    ncols: int,
    context: _ProbeContext | None = None,
) -> None:
    """Call ``*_source_validate``; the caller holds `session._serialize()`.

    A non-OK status is reported as a failure of `source_validate` itself
    when `context` is None, else as a failure of ``context.operation``,
    whose unknown-symbol short-circuit validates instead of querying.
    """
    status = _source_fn(session, "source_validate")(
        session._handle, relation_b, ctypes.c_uint32(ncols)
    )
    if context is None:
        raise_for_source_status(
            int(status), relation=relation, visited=0, max_rows=None, operation="source_validate"
        )
    else:
        raise_for_source_status(
            int(status),
            relation=relation,
            visited=0,
            max_rows=context.max_rows,
            operation=context.operation,
        )


def _inspection_prelude(session: Any, op: str, relation: str) -> bytes:
    """Checks shared by every inspection call, before any C call."""
    relation_b = _encode_relation(relation)
    if session._closed:
        raise ExecError("session is closed")
    _require_source_inspection_api(f"{type(session).__name__}.{op}")
    return relation_b


def _run_source_count(
    session: Any, relation: str, row: object, max_rows: object, encode: _ProbeEncoder
) -> int:
    """Shared core of `source_count` for both session classes."""
    _refuse_during_source_visit(session, "source_count")
    bound = _validate_max_rows(max_rows)
    values = _probe_values(row)
    relation_b = _inspection_prelude(session, "source_count", relation)
    with session._serialize():
        context = _ProbeContext("source_count", relation, bound)
        encoded = [encode(v, context) for v in values]
        lanes = [lane for lane in encoded if lane is not None]
        if len(lanes) != len(encoded):
            # A str the session never interned has no id, so no row
            # holds it in a symbol column and the answer is 0 -- but
            # only for a relation the call is valid for, at the width
            # the caller passed: a failure is never absence. (A str on
            # an int64 column stands for its future id; documented.)
            _source_validate_call(session, relation, relation_b, len(encoded), context)
            return 0
        arr = (ctypes.c_int64 * len(lanes))(*lanes)
        out = ctypes.c_uint64(0)
        status = _source_fn(session, "source_count")(
            session._handle,
            relation_b,
            arr,
            ctypes.c_uint32(len(lanes)),
            ctypes.c_uint64(bound),
            ctypes.byref(out),
        )
    raise_for_source_status(
        int(status), relation=relation, visited=0, max_rows=bound, operation="source_count"
    )
    return int(out.value)


def _run_source_key_exists(
    session: Any,
    relation: str,
    key: object,
    max_rows: object,
    encode: _ProbeEncoder,
    width: Callable[[], int],
) -> bool:
    """Shared core of `source_key_exists` for both session classes.

    `width` gives the declared width; it is only needed when `key` is a
    symbol the session never interned.
    """
    _refuse_during_source_visit(session, "source_key_exists")
    bound = _validate_max_rows(max_rows)
    relation_b = _inspection_prelude(session, "source_key_exists", relation)
    with session._serialize():
        context = _ProbeContext("source_key_exists", relation, bound)
        lane = encode(key, context)
        if lane is None:
            _source_validate_call(session, relation, relation_b, width(), context)
            return False
        out = ctypes.c_bool(False)
        status = _source_fn(session, "source_key_exists")(
            session._handle,
            relation_b,
            ctypes.c_int64(lane),
            ctypes.c_uint64(bound),
            ctypes.byref(out),
        )
    raise_for_source_status(
        int(status), relation=relation, visited=0, max_rows=bound, operation="source_key_exists"
    )
    return bool(out.value)


def _run_source_validate(
    session: Any, relation: str, ncols: object, width: Callable[[], int]
) -> None:
    """Shared core of `source_validate` for both session classes."""
    _refuse_during_source_visit(session, "source_validate")
    expected = _validate_ncols(ncols) if ncols is not None else None
    relation_b = _inspection_prelude(session, "source_validate", relation)
    with session._serialize():
        _source_validate_call(
            session, relation, relation_b, expected if expected is not None else width()
        )


def _run_lookup_symbol(session: Any, text: object) -> int | None:
    """Shared core of `lookup_symbol` for both session classes."""
    _refuse_during_source_visit(session, "lookup_symbol")
    if not isinstance(text, str):
        raise TypeError(f"symbol must be a str, not {type(text).__name__}")
    if session._closed:
        raise ExecError("session is closed")
    _require_source_inspection_api(f"{type(session).__name__}.lookup_symbol")
    with session._serialize():
        return _source_lookup(session, text)


def _run_symbol_text(session: Any, sym_id: object) -> str | None:
    """Shared core of `symbol_text` for both session classes.

    Unlike `lookup_symbol` and the source queries, `*_symbol_text` is
    lock-free and safe to call from inside delta, snapshot, and
    source-visit callbacks without returning BUSY.
    """
    sid = _validate_symbol_id(sym_id)
    if hasattr(session, "_check_usable"):
        session._check_usable()
    elif session._closed:
        raise ExecError("session is closed")
    if not has_symbol_text_api():
        raise WirelogVersionError(
            f"{type(session).__name__}.symbol_text requires libwirelog >= "
            f"{SYMBOL_TEXT_MIN_WIRELOG}"
        )
    out_text = ctypes.c_char_p(None)
    found = ctypes.c_bool(False)
    with session._serialize():
        status = _source_fn(session, "symbol_text")(
            session._handle,
            ctypes.c_int64(sid),
            ctypes.byref(out_text),
            ctypes.byref(found),
        )
    raise_for_source_status(
        int(status), relation="", visited=0, max_rows=None, operation="symbol_text"
    )
    if found.value and out_text.value is not None:
        return str(out_text.value.decode("utf-8"))
    return None


def _weak_reverse_intern(session: Any) -> Callable[[int], str | None]:
    """Return a reverse-intern callback that does not keep `session` alive
    in a reference cycle with its `InternTable`."""
    ref = weakref.ref(session)

    def _reverse(sym_id: int) -> str | None:
        s = ref()
        if s is None:
            return None
        return s._reverse_intern_raw(sym_id)  # type: ignore[no-any-return]

    return _reverse


class _NullCM:
    """Context manager that does nothing — used when the session was
    constructed with `lock=False`."""

    def __enter__(self) -> _NullCM:
        return self

    def __exit__(self, *exc: object) -> None:
        return None


class EasySession(AbstractContextManager["EasySession"]):
    """Pythonic wrapper over `wirelog_easy_*`.

    Use as a context manager:

        with EasySession(SRC) as s:
            s.insert("rel", ["alice", "bob"])

    String values are auto-interned through a per-session
    `InternTable`. Concurrent calls from multiple Python threads are
    serialised through an internal `RLock` (opt out with `lock=False`).
    """

    def __init__(
        self,
        dl_src: str,
        *,
        num_workers: int = 0,
        eager_build: bool = False,
        lock: bool = True,
    ) -> None:
        self._owned = OwnedEasySession()
        opts = EasyOpenOptsStruct(
            size=EASY_OPEN_OPTS_SIZE,
            num_workers=int(num_workers),
            eager_build=bool(eager_build),
            _reserved=None,
        )
        rc = LIB.wirelog_easy_open_opts(
            dl_src.encode("utf-8"),
            ctypes.byref(opts),
            ctypes.byref(self._owned),
        )
        check(rc)
        if not self._owned.value:
            raise ExecError("wirelog_easy_open_opts returned a NULL handle")

        self._lock: SignalSafeRLock | None = SignalSafeRLock() if lock else None
        self._closed: bool = False
        self._freed: bool = False
        self._mode: _Mode = _Mode.UNSET
        # Thread running a source visit on this session, and its relation (#205).
        self._source_visit_owner: int | None = None
        self._source_visit_relation: str | None = None
        self._intern = InternTable(self._intern_raw, reverse_fn=_weak_reverse_intern(self))
        self._compounds: list[Compound] = []

        # Optional side-program for Python-level introspection (#47):
        # parses the same source again so callers can ask for schemas
        # and inline facts without crossing the wirelog easy handle.
        # If a re-parse fails (e.g. wirelog's parser disagrees with
        # the easy facade about what is well-formed) we keep `None` so
        # `preview_inline_facts` falls back to an empty list rather
        # than aborting the session.
        try:
            self._schema_program: Program | None = Program.from_string(dl_src)
        except Exception:
            self._schema_program = None
        # Per-relation Schema cache (#43). Populated lazily by
        # `_schema_for(rel)`; `step()` / `snapshot()` decode rows
        # through this cache so the wirelog program is only consulted
        # once per relation.
        self._schema_cache: dict[str, Schema] = {}
        # Delta-mode callback handle (#10). Created lazily on the
        # first `set_delta_callback` / `step` call.
        self._delta_cb: CallbackHandle | None = None
        # Keep ctypes input buffers alive until the next evaluating
        # easy-facade call.  The C incremental path may retain pointers
        # from insert/remove and consume them during step/snapshot.
        self._pending_easy_inputs: list[tuple[bytes, Any]] = []

    @property
    def _handle(self) -> EasySessionHandle:
        if self._closed:
            raise ExecError("session is closed")
        return self._owned

    # --- intern -------------------------------------------------------------

    def _intern_raw(self, symbol_bytes: bytes) -> int:
        return int(LIB.wirelog_easy_intern(self._handle, symbol_bytes))

    def _reverse_intern_raw(self, sym_id: int) -> str | None:
        if self._closed or not has_symbol_text_api():
            return None
        return self.symbol_text(sym_id)

    def intern(self, value: str) -> int:
        """Return the id wirelog assigns to `value`. Cached after the
        first call for the same string."""
        with self._serialize():
            return self._intern.intern(value)

    # --- schema cache (#43) ------------------------------------------------

    def _schema_for(self, relation: str) -> Schema:
        """Return the relation's `Schema`, cached after the first lookup.

        Used by the forthcoming `step()` / `snapshot()` (and the existing
        `_decode_row` helper in the advanced `Session`) to turn raw
        `int64` rows back into typed Python values.

        Raises `ExecError` if the relation is not declared in the
        owned program, or if the helper Program could not be built at
        session open time.
        """
        cached = self._schema_cache.get(relation)
        if cached is not None:
            return cached
        if self._schema_program is None:
            raise ExecError(f"schema cache is closed; cannot decode relation {relation!r}")
        sch = self._schema_program.schema(relation)
        if sch is None:
            raise ExecError(f"no schema for relation: {relation!r}")
        self._schema_cache[relation] = sch
        return sch

    # --- inline-fact preview (#47) -----------------------------------------

    def preview_inline_facts(self, relation: str) -> list[tuple[object, ...]]:
        """Return rows already present in `relation` from inline `.dl`
        facts at session open time.

        Use this to dedupe against the EDB before calling `insert()`:

            already = set(s.preview_inline_facts("friend"))
            for row in incoming:
                if tuple(row) not in already:
                    s.insert("friend", row)

        Otherwise, reinserting an inline fact raises the row's z-set
        multiplicity to +2; a single `remove()` will not retract it.

        Returns an empty list if the side-program parse failed at
        construction (i.e. PyreWire could not build a Python-side view
        of the program).
        """
        if self._schema_program is None:
            return []
        try:
            return self._schema_program.facts(relation, intern=self._intern)
        except ExecError:
            return []

    def insert_with_dedupe(self, relation: str, row: Row) -> bool:
        """Insert `row` only if it is not already in `relation` from
        inline facts. Returns True if a new row was inserted, False if
        it was a duplicate that was skipped.

        Raises:
            ValueError: an integer does not fit in a signed 64-bit lane.
        """
        _refuse_during_source_visit(self, "insert_with_dedupe")
        existing = {tuple(r) for r in self.preview_inline_facts(relation)}
        if tuple(row) in existing:
            return False
        self.insert(relation, row)
        return True

    # --- insert / remove ----------------------------------------------------

    def insert(self, relation: str, row: Row) -> None:
        """Insert one row. Each `str` element is auto-interned.

        Raises:
            ValueError: an integer does not fit in a signed 64-bit lane.
        """
        _refuse_during_source_visit(self, "insert")
        ids = self._row_to_int64(row)
        arr = (ctypes.c_int64 * len(ids))(*ids)
        relation_b = relation.encode("utf-8")
        with self._serialize():
            rc = LIB.wirelog_easy_insert(
                self._handle,
                relation_b,
                arr,
                ctypes.c_uint32(len(ids)),
            )
        check(rc)
        self._pending_easy_inputs.append((relation_b, arr))

    def remove(self, relation: str, row: Row) -> None:
        """Retract one row (z-set multiplicity decrement by 1).

        Raises:
            ValueError: an integer does not fit in a signed 64-bit lane.
        """
        _refuse_during_source_visit(self, "remove")
        ids = self._row_to_int64(row)
        arr = (ctypes.c_int64 * len(ids))(*ids)
        relation_b = relation.encode("utf-8")
        with self._serialize():
            rc = LIB.wirelog_easy_remove(
                self._handle,
                relation_b,
                arr,
                ctypes.c_uint32(len(ids)),
            )
        check(rc)
        self._pending_easy_inputs.append((relation_b, arr))

    # --- host source visit (#205) ------------------------------------------

    def source_visit(
        self,
        relation: str,
        visit: SourceRowVisitor,
        *,
        max_rows: int,
    ) -> SourceVisitResult:
        """Pass every host source row of `relation` to `visit`.

        Host source rows are the rows inserted with `insert` /
        `insert_sym` and not removed: for a rule head, only the rows the
        host put there, never rows derived by rules. Nothing is
        evaluated and no session mode is committed. Rows arrive in an
        unspecified order; a row inserted twice is visited twice. Before
        the session is first built (insert, remove, step, ...), a
        supported relation visits no rows.

        `visit` receives the decoded row (``STRING`` columns as ``str``
        via the session's intern table) and runs on the calling thread
        while the session is reserved. Returning ``False`` stops the
        visit; any other value, ``None`` included, continues. Inside
        `visit`, `intern` and pure-Python helpers work, but every
        mutating, evaluating or closing method of this session raises
        `SourceQueryBusyError`. An exception raised by `visit` stops the
        visit and propagates from this call.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            visit: Row callback.
            max_rows: Maximum number of rows to visit (required; no
                default). ``0`` only succeeds on an empty relation.

        Returns:
            How many rows were visited and whether the visit completed.

        Raises:
            SourceQueryWorkLimitError: More than `max_rows` rows exist;
                ``exc.visited`` callbacks already ran.
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status.
            WirelogVersionError: libwirelog is older than 0.73.0.
            ExecError: The session is closed, or its schema view is
                unavailable.
        """
        _refuse_during_source_visit(self, "source_visit")
        bound = _validate_max_rows(max_rows)
        relation_b = _encode_relation(relation)
        if self._closed:
            raise ExecError("session is closed")
        _require_source_visit_api("EasySession.source_visit")
        ncols = self._declared_width(relation)

        def decode(ids: tuple[int, ...]) -> tuple[object, ...]:
            return self._decode_row(relation, ids)

        return _run_source_visit(
            self,
            LIB.wirelog_easy_source_visit,
            relation,
            relation_b,
            ncols,
            bound,
            decode,
            visit,
        )

    def source_rows(self, relation: str, *, max_rows: int) -> list[tuple[object, ...]]:
        """Return every host source row of `relation`, decoded.

        Collects `source_visit`; see it for what counts as a source row.
        Raises `SourceQueryWorkLimitError` (and returns nothing partial)
        if the relation holds more than `max_rows` source rows.
        """
        _refuse_during_source_visit(self, "source_rows")
        rows: list[tuple[object, ...]] = []
        self.source_visit(relation, rows.append, max_rows=max_rows)
        return rows

    # --- host source inspection (#208) -------------------------------------

    _SOURCE_PREFIX = "wirelog_easy_"

    def _probe_lane(self, value: object, context: _ProbeContext) -> int | None:
        """Encode one probe value like `insert` does, without interning.

        ``str`` is looked up, never interned: None means the session has
        never seen the symbol.
        """
        if isinstance(value, bool):
            return 1 if value else 0
        if isinstance(value, int):
            return check_int64(int(value))
        if isinstance(value, float):
            return ctypes.c_int64.from_buffer_copy(ctypes.c_double(value)).value
        if isinstance(value, str):
            return _source_lookup(self, value, context)
        raise TypeError(f"unsupported row value type: {type(value).__name__}")

    def _declared_width(self, relation: str) -> int:
        if self._schema_program is None:
            raise ExecError(
                f"schema unavailable for this session; cannot size a source query "
                f"of {relation!r}"
            )
        return _source_query_width(self._schema_program.schema(relation))

    def source_count(self, relation: str, row: Sequence[object], *, max_rows: int) -> int:
        """Count the host source occurrences of `row` in `relation`.

        Host source rows are what `source_visit` visits: rows inserted
        and not removed, never rows derived by rules. A row inserted
        twice counts 2. Nothing is evaluated, no session mode is
        committed, and the lazy session is not built (before the first
        build, every supported relation counts 0).

        Values encode as `insert` encodes them, except that a ``str`` is
        looked up instead of interned, so this never grows the intern
        table. A ``str`` the session never interned has no id, so no row
        holds it in a ``symbol`` column: the count is 0 once `relation`
        validates at ``len(row)`` columns, and other lanes are not
        checked then (nor is `max_rows`).

        A ``str`` aimed at an ``int64`` column stands for its intern id,
        exactly as in `insert`. Until it is interned that answer is 0
        too, but it can change once something interns the string, with
        no change to the source. Pass ints for ``int64`` columns.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            row: One value per declared column.
            max_rows: Maximum number of source rows to examine
                (required); counting needs the whole source.

        Returns:
            The number of source occurrences equal to `row`.

        Raises:
            SourceQueryWorkLimitError: The source holds more than
                `max_rows` rows.
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status, for instance a
                row of the wrong width (``INVALID_ARGUMENT``).
            TypeError: `row` is a bare string, or holds an unsupported
                value type.
            ValueError: `row` is empty, or an int does not fit in int64.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session is closed.
        """
        return _run_source_count(self, relation, row, max_rows, self._probe_lane)

    def source_key_exists(self, relation: str, key: object, *, max_rows: int) -> bool:
        """Report whether a host source row of `relation` has `key` first.

        The whole declared schema is validated, then the source is
        scanned: True may be answered at the first match, False only
        after every source row was examined, so a nonempty source needs
        `max_rows` to reach its end. `key` encodes like a value of
        `source_count`; a ``str`` the session never interned answers
        False once `relation` validates, with the same ``int64``-column
        caveat as `source_count`.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            key: Value of the first column.
            max_rows: Maximum number of source rows to examine
                (required).

        Returns:
            True when some source row has `key` in its first column.

        Raises:
            SourceQueryWorkLimitError: `max_rows` rows were examined
                without a match and more remain.
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status.
            TypeError: `key` has an unsupported type.
            ValueError: An int `key` does not fit in int64.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session is closed, or its schema view is
                unavailable when an unknown symbol needs the width.
        """
        return _run_source_key_exists(
            self,
            relation,
            key,
            max_rows,
            self._probe_lane,
            lambda: self._declared_width(relation),
        )

    def source_validate(self, relation: str, ncols: int | None = None) -> None:
        """Check that `relation` can be inspected at `ncols` columns.

        Validates session state, relation identity, schema, origin,
        width and source storage without reading any row. Success says
        nothing about which rows are present.

        Args:
            relation: Relation name.
            ncols: The width to check; defaults to the declared width.

        Raises:
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status, for instance a
                width that does not match (``INVALID_ARGUMENT``).
            TypeError: `ncols` is not an int.
            ValueError: `ncols` is outside ``1 .. 2**32 - 1``.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session is closed, or its schema view is
                unavailable when `ncols` is omitted.
        """
        _run_source_validate(self, relation, ncols, lambda: self._declared_width(relation))

    def lookup_symbol(self, text: str) -> int | None:
        """Return the intern id of `text`, or None, without interning it.

        Unlike `intern`, a miss leaves the intern table unchanged. A
        miss holds only until something interns: `intern`, `insert` and
        `insert_sym` with a new string, or a `step` whose rules build
        strings.

        Args:
            text: Symbol text.

        Returns:
            The id, or None when the session has never interned `text`.

        Raises:
            SourceQueryBusyError: Called from inside a visit callback.
            TypeError: `text` is not a ``str``.
            ValueError: `text` holds a NUL or cannot be encoded as UTF-8.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session is closed.
        """
        return _run_lookup_symbol(self, text)

    def symbol_text(self, sym_id: int) -> str | None:
        """Return the text for an interned symbol id, or None if not found.

        Reads the session's intern table without interning anything or
        triggering evaluation. Safe to call from inside delta, snapshot,
        and `source_visit` callbacks. Copies the C string into an owned
        Python ``str`` before returning.

        Args:
            sym_id: Signed 64-bit symbol id.

        Returns:
            The symbol text (including ``""`` if interned), or ``None`` if
            `sym_id` is unknown, negative, or out of range.

        Raises:
            TypeError: `sym_id` is a ``bool`` or not an integer.
            ValueError: `sym_id` is outside signed 64-bit integer range.
            WirelogVersionError: libwirelog is older than 0.74.0.
            ExecError: The session is closed.
        """
        return _run_symbol_text(self, sym_id)

    # --- variadic *_sym wrappers (#44) -------------------------------------
    #
    # `wirelog_easy_insert_sym` / `remove_sym` are variadic in C: a fixed
    # `(session, relation)` prefix, then up to 16 `const char *` symbols,
    # then a NULL sentinel. On Apple Silicon (macOS arm64) variadic
    # functions use a different ABI than fixed-arity functions, and
    # ctypes needs `argtypes` to describe *only* the fixed arguments —
    # the variadic tail uses the platform's variadic ABI from there.
    # See https://docs.python.org/3/library/ctypes.html#calling-variadic-functions
    #
    # On non-Apple-arm64 platforms this still works because ctypes uses
    # the fixed signature for the leading args and the platform's
    # default convention for the rest.

    _SYM_MAX = 16
    _SYM_FIXED_ARGTYPES = (EasySessionHandle, ctypes.c_char_p)

    # --- step / set_delta_callback / snapshot (#10 + #11) ----------------

    def set_delta_callback(
        self,
        fn: Callable[[tuple[str, tuple[object, ...], int]], None] | None,
    ) -> None:
        """Register (or clear) a user callable invoked once per delta
        produced by `step()`. Commits the session to INCREMENTAL mode.

        Rejects `wirelog_easy_print_delta` (and other ctypes function
        pointers that alias it) — the C function aborts the process on
        a missing reverse-intern. Use
        :func:`pyrewire.helpers.make_safe_print_delta` instead.
        """
        _refuse_during_source_visit(self, "set_delta_callback")
        if fn is not None:
            from .helpers import is_wirelog_print_delta

            if is_wirelog_print_delta(fn):
                raise TypeError(
                    "Refusing to register wirelog_easy_print_delta as a "
                    "Python delta callback: it calls abort() on a missing "
                    "reverse-intern. Use "
                    "pyrewire.helpers.make_safe_print_delta(session._intern) "
                    "instead."
                )
        self._require_mode(_Mode.INCREMENTAL)
        if fn is None:
            if self._delta_cb is not None:
                self._delta_cb = None  # first, so an interrupted call is not trusted
                with self._serialize():
                    rc = LIB.wirelog_easy_set_delta_cb(self._handle, OnDeltaFn(), None)
                check(rc)
            return
        if self._delta_cb is None:
            cb = CallbackHandle("delta")
            with self._serialize():
                rc = LIB.wirelog_easy_set_delta_cb(self._handle, cb.fn, cb.user_data)
            check(rc)
            self._delta_cb = cb  # only once wirelog has it
        self._delta_cb._state.user_fn = fn

    def step(self) -> list[tuple[str, tuple[object, ...], int]]:
        """Drive one fixpoint step. Returns decoded delta events with
        `STRING` columns reverse-interned through the session's
        `InternTable` and numeric/bool/float columns decoded by the
        per-relation schema cache. Commits the session to INCREMENTAL
        mode.

        An exception raised by a signal handler, such as Ctrl-C, is raised
        when wirelog returns. The session can still be used, but the delta of
        that step is lost.
        """
        _refuse_during_source_visit(self, "step")
        self._require_mode(_Mode.INCREMENTAL)
        if self._delta_cb is None:
            cb = CallbackHandle("delta")
            with self._serialize():
                rc = LIB.wirelog_easy_set_delta_cb(self._handle, cb.fn, cb.user_data)
            check(rc)
            self._delta_cb = cb  # only once wirelog has it
        cb = self._delta_cb
        with self._serialize():
            cb.reset()
            rc = call_c(LIB.wirelog_easy_step, self._handle, stored=cb.take_error)
            events = cb.drain()
        check(rc)
        self._pending_easy_inputs.clear()
        decoded: list[tuple[str, tuple[object, ...], int]] = []
        for _kind, rel, ids, diff in events:
            decoded.append((rel, self._decode_row(rel, ids), int(diff)))
        user_fn = self._delta_cb._state.user_fn
        if user_fn is not None:
            for ev in decoded:
                user_fn(ev)
        return decoded

    def snapshot(self, relation: str) -> list[tuple[object, ...]]:
        """Forward every IDB tuple of `relation` via a one-shot
        callback. Commits the session to QUERY mode."""
        _refuse_during_source_visit(self, "snapshot")
        self._require_mode(_Mode.QUERY)
        cb = CallbackHandle("tuple")
        try:
            with self._serialize():
                rc = call_c(
                    LIB.wirelog_easy_snapshot,
                    self._handle,
                    relation.encode("utf-8"),
                    cb.fn,
                    cb.user_data,
                    stored=cb.take_error,
                )
            events = cb.drain()
            check(rc)
            self._pending_easy_inputs.clear()
        finally:
            cb.close()
        return [self._decode_row(rel, ids) for _kind, rel, ids in events]

    def _decode_row(self, relation: str, ids: tuple[int, ...]) -> tuple[object, ...]:
        """Map an int64 row back to typed Python values via the schema
        cache and the session's InternTable."""
        try:
            sch = self._schema_for(relation)
        except ExecError:
            # Unknown relation — surface raw ids rather than crashing.
            return tuple(int(v) for v in ids)
        out: list[object] = []
        ncols = min(len(sch.columns), len(ids))
        for i in range(ncols):
            col = sch.columns[i]
            raw = ids[i]
            if col.type == ColumnType.STRING:
                try:
                    out.append(self._intern.lookup(int(raw)))
                except WirelogInternError:
                    out.append(int(raw))
            elif col.type == ColumnType.BOOL:
                out.append(bool(raw))
            elif col.type == ColumnType.FLOAT:
                out.append(ctypes.c_double.from_buffer_copy(ctypes.c_int64(raw)).value)
            else:
                out.append(int(raw))
        for j in range(ncols, len(ids)):
            out.append(int(ids[j]))
        return tuple(out)

    def insert_sym(self, relation: str, *symbols: str) -> None:
        """Insert one row by listing its `STRING` symbols inline.

        Equivalent to `insert(relation, list(symbols))` but routed
        through `wirelog_easy_insert_sym` for ABI parity with the C
        surface. Symbols are interned by wirelog; PyreWire mirrors
        them into its reverse-intern cache after the call succeeds.

        Caps at 16 symbols per call (wirelog header constraint).
        """
        _refuse_during_source_visit(self, "insert_sym")
        self._sym_call(LIB.wirelog_easy_insert_sym, relation, symbols)

    def remove_sym(self, relation: str, *symbols: str) -> None:
        """Retract one row by inline symbols (z-set decrement)."""
        _refuse_during_source_visit(self, "remove_sym")
        self._sym_call(LIB.wirelog_easy_remove_sym, relation, symbols)

    def _sym_call(self, fn: Any, relation: str, symbols: tuple[str, ...]) -> None:
        self._require_mode(_Mode.INCREMENTAL)
        if len(symbols) > self._SYM_MAX:
            raise ValueError(
                f"wirelog_easy_{{insert,remove}}_sym accepts at most "
                f"{self._SYM_MAX} symbols per call (got {len(symbols)})"
            )
        # Set argtypes for the FIXED arguments only; ctypes uses the
        # platform's variadic ABI for the remaining `const char *`
        # symbols + NULL terminator. Pre-wrap each variadic arg in
        # `c_char_p` so the default ctypes coercion is bypassed.
        prev_argtypes = fn.argtypes
        relation_b = relation.encode("utf-8")
        try:
            with self._serialize():
                fn.argtypes = list(self._SYM_FIXED_ARGTYPES)
                args: list[Any] = [self._handle, relation_b]
                args.extend(ctypes.c_char_p(s.encode("utf-8")) for s in symbols)
                args.append(ctypes.c_char_p(None))  # NULL terminator
                rc = fn(*args)
        finally:
            fn.argtypes = prev_argtypes
        check(rc)
        self._pending_easy_inputs.append((relation_b, args))
        for s in symbols:
            self._intern.intern(s)

    def _row_to_int64(self, row: Row) -> list[int]:
        out: list[int] = []
        # Strings are interned last, so a row refused for another value
        # leaves no symbol behind.
        strings: list[tuple[int, str]] = []
        for v in row:
            if isinstance(v, bool):
                out.append(1 if v else 0)
            elif isinstance(v, int):
                out.append(check_int64(int(v)))
            elif isinstance(v, float):
                # wirelog FLOAT columns travel as int64 bit-patterns at
                # the public API; round-trip through c_double / c_int64.
                out.append(ctypes.c_int64.from_buffer_copy(ctypes.c_double(v)).value)
            elif isinstance(v, str):
                strings.append((len(out), v))
                out.append(0)
            else:
                raise TypeError(f"unsupported row value type: {type(v).__name__}")
        for index, text in strings:
            out[index] = self._intern.intern(text)
        return out

    # --- compounds ----------------------------------------------------------

    def make_compound(self, functor: str, args: Sequence[CompoundArg]) -> Compound:
        """Allocate a session-local compound.

        Every argument is checked before wirelog is called, so a refused
        argument creates no compound. See `CompoundArg` for the rules.

        Args:
            functor: The compound's functor name.
            args: The compound's arguments.

        Returns:
            The compound. It becomes invalid when this session is closed.

        Raises:
            ValueError: An argument's type is FLOAT or unknown, or its
                value does not fit in the 64-bit lane of its type, or is a
                float that does not name an exactly representable integer.
            TypeError: An argument's value is a `str` or `bytes`, or is
                neither integer-like nor float-like.
        """
        _refuse_during_source_visit(self, "make_compound")
        h = _make_compound_call(
            LIB.wirelog_easy_make_compound,
            self._handle,
            functor,
            args,
            self._serialize(),
        )
        c = Compound(self, functor, len(args), h)
        self._compounds.append(c)
        return c

    # --- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        """Idempotently free the underlying wirelog handle."""
        if self._freed:
            return
        _refuse_during_source_visit(self, "close")
        with self._lock if self._lock is not None else _NullCM():
            self._closed = True  # first, so an interrupted close() refuses further calls
            for c in self._compounds:
                c.invalidate()
            self._compounds.clear()
            if self._schema_program is not None:
                self._schema_program.close()
                self._schema_program = None
            self._schema_cache.clear()
            self._pending_easy_inputs.clear()
            if self._delta_cb is not None:
                # Best-effort clear before tearing down the slot;
                # wirelog may have already invalidated the pointer.
                try:
                    LIB.wirelog_easy_set_delta_cb(self._owned, OnDeltaFn(), None)
                except Exception:
                    pass
                self._delta_cb.close()
                self._delta_cb = None
            self._owned.free()
            # Only now may another thread skip the lock: the C call is over.
            self._freed = True

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # --- internals ----------------------------------------------------------

    def _serialize(self) -> Any:
        """Return the lock context (no-op when `lock=False`)."""
        return self._lock if self._lock is not None else _NullCM()

    def _require_mode(self, want: _Mode) -> None:
        """One-way transition: first call commits the mode; subsequent
        calls in the other mode raise `WirelogModeError`. Used by #10
        and #11 — this issue's surface (intern/insert/remove) does not
        commit a mode by itself."""
        from ._core.errors import WirelogModeError

        if self._mode == _Mode.UNSET:
            self._mode = want
            return
        if self._mode != want:
            raise WirelogModeError(
                f"session is in {self._mode.name} mode; "
                f"{want.name} operation rejected. Close and reopen the "
                "session to switch modes."
            )


class Session(AbstractContextManager["Session"]):
    """Wrapper over the wirelog *advanced* session API (`wirelog_session_*`).

    The advanced API differs from `EasySession` in four ways:

    1. **Caller-owned program.** Pass a `Program` you created (and own).
       The session borrows it: its reference keeps the program from being
       garbage collected, but not from being closed. After
       `program.close()`, methods that call wirelog raise
       `ExecError("Program is closed")`, and `close()` still works.
       wirelog's program is freed after the session in any case.
    2. **Backend selection.** Choose `BackendKind.DEFAULT` or
       `BackendKind.COLUMNAR` and a worker count at construction.
    3. **Batched insert / remove.** Pass a sequence of int64 rows in
       one FFI call.
    4. **No automatic string interning.** Callers either supply int64
       row values or pre-seed the intern table with `seed_intern`.

    Mode machine: the first `step()` or `set_delta_callback()` commits
    the session to INCREMENTAL mode; the first `snapshot()` commits it
    to QUERY mode. Crossing modes raises `WirelogModeError`.
    """

    def __init__(
        self,
        program: Program,
        *,
        backend: BackendKind = BackendKind.DEFAULT,
        num_workers: int = 0,
        lock: bool = True,
    ) -> None:
        self._program = program  # strong reference — program is borrowed
        self._owned = OwnedSession()
        self._lock: SignalSafeRLock | None = SignalSafeRLock() if lock else None
        self._closed: bool = False
        self._freed: bool = False
        self._mode: _Mode = _Mode.UNSET
        # Thread running a source visit on this session, and its relation (#205).
        self._source_visit_owner: int | None = None
        self._source_visit_relation: str | None = None
        self._delta_cb: CallbackHandle | None = None
        self._intern = InternTable(self._reject_intern, reverse_fn=_weak_reverse_intern(self))
        self._compounds: list[Compound] = []
        # Last, so that no interrupt can leave the constructor with a live session.
        try:
            if program._closed:
                raise ExecError("Program is closed")
            handle = program._owned
            if not handle.lend(self._owned):
                raise ExecError("Program is closed")
            rc = LIB.wirelog_session_create(
                handle,
                ctypes.c_int(int(backend)),
                ctypes.c_uint32(int(num_workers)),
                ctypes.byref(self._owned),
            )
            check(rc)
            if not self._owned.value:
                raise ExecError("wirelog_session_create returned a NULL handle")
        except BaseException:
            # `__del__` would be too late: the traceback keeps this object alive,
            # and the caller may free the program first.
            self._owned.free()
            raise

    def _check_usable(self) -> None:
        if self._closed:
            raise ExecError("session is closed")
        if self._program._closed:  # wirelog would use the freed program
            raise ExecError("Program is closed")

    @property
    def _handle(self) -> SessionHandle:
        self._check_usable()
        return self._owned

    # --- intern ------------------------------------------------------------

    @staticmethod
    def _reject_intern(_b: bytes) -> int:
        raise WirelogInternError(
            "advanced Session has no public intern API; supply int64 values "
            "directly or call seed_intern(value, id) for known pairs"
        )

    def _reverse_intern_raw(self, sym_id: int) -> str | None:
        if self._closed or self._program._closed or not has_symbol_text_api():
            return None
        return self.symbol_text(sym_id)

    def seed_intern(self, value: str, sym_id: int) -> None:
        """Pre-populate the (value, id) pair in the reverse-intern cache."""
        self._intern.remember(int(sym_id), value)

    @property
    def intern_table(self) -> InternTable:
        return self._intern

    # --- inline-fact preview (#47) -----------------------------------------

    def preview_inline_facts(self, relation: str) -> list[tuple[object, ...]]:
        """Return rows already present in `relation` from inline `.dl`
        facts in the borrowed program.

        STRING columns are reverse-interned through this session's
        `InternTable`. Because the advanced session has no public
        forward-intern entry point, callers that want decoded strings
        should `seed_intern(value, id)` for every known pair before
        calling this method.

        Returns an empty list if the relation is unknown to the program.

        Raises:
            ExecError: The program is closed.
        """
        if self._program._closed:  # not an unknown relation
            raise ExecError("Program is closed")
        try:
            return self._program.facts(relation, intern=self._intern)
        except ExecError:
            return []

    # --- insert / remove ---------------------------------------------------

    def _flatten(self, rows: Sequence[Sequence[int]]) -> tuple[Any, int, int]:
        if not rows:
            return None, 0, 0
        ncols = len(rows[0])
        if ncols == 0:
            raise ValueError("rows must have at least one column")
        flat = (ctypes.c_int64 * (ncols * len(rows)))()
        for i, r in enumerate(rows):
            if len(r) != ncols:
                raise ValueError(f"row {i} has {len(r)} cols, expected {ncols} (first row)")
            for j, v in enumerate(r):
                try:
                    value = int(v)
                except OverflowError as exc:  # an infinity
                    raise ValueError(f"value {v} does not fit in a signed 64-bit lane") from exc
                # Compared here, not in `check_int64`: a call per value is
                # measurable on a large list, and ctypes would cut it silently.
                if not INT64_MIN <= value <= INT64_MAX:
                    check_int64(value)
                flat[i * ncols + j] = value
        return flat, len(rows), ncols

    def insert(self, relation: str, rows: Sequence[Sequence[int]]) -> None:
        """Batched insert. Every value must already be an `int64`.

        Raises:
            ValueError: a value does not fit in a signed 64-bit lane, or the
                rows differ in width. No row is inserted.
        """
        _refuse_during_source_visit(self, "insert")
        self._require_mode(_Mode.INCREMENTAL)
        flat, nrows, ncols = self._flatten(rows)
        if not nrows:
            return
        with self._serialize():
            rc = LIB.wirelog_session_insert(
                self._handle,
                relation.encode("utf-8"),
                flat,
                ctypes.c_uint32(nrows),
                ctypes.c_uint32(ncols),
            )
        check(rc)

    def remove(self, relation: str, rows: Sequence[Sequence[int]]) -> None:
        """Batched retract (z-set multiplicity decrement by 1 per row).

        Raises:
            ValueError: a value does not fit in a signed 64-bit lane, or the
                rows differ in width. No row is removed.
        """
        _refuse_during_source_visit(self, "remove")
        self._require_mode(_Mode.INCREMENTAL)
        flat, nrows, ncols = self._flatten(rows)
        if not nrows:
            return
        with self._serialize():
            rc = LIB.wirelog_session_remove(
                self._handle,
                relation.encode("utf-8"),
                flat,
                ctypes.c_uint32(nrows),
                ctypes.c_uint32(ncols),
            )
        check(rc)

    # --- typed rows: the FLOAT-capable path --------------------------------
    #
    # `insert` / `remove` above carry `int64_t` lanes. What happens to a
    # Python float there is NOT a bit reinterpret: `_flatten` calls
    # `int(v)`, so on an integer relation 2.9 is stored truncated as 2.
    # On a relation that declares a FLOAT column the engine does not get
    # that far: `wirelog_session_insert` and `wirelog_session_remove`
    # refuse that relation, while `set_delta_cb` and the untyped snapshot
    # refuse whenever the program carries a float anywhere - including in
    # a compound slot, not only as a declared column. So `insert()` into
    # such a relation, and `step()` / `snapshot()` on such a program, all
    # raise `ExecError`.
    # The typed entry points carry an explicit per-column type alongside
    # the bits, which is what makes a FLOAT column usable from a session
    # at all. Requires wirelog >= 0.60.0.

    @staticmethod
    def _require_typed_row_api(method: str) -> None:
        if not has_typed_row_api():
            raise WirelogVersionError(
                f"Session.{method} requires libwirelog with the typed row entry "
                f"points (wirelog >= 0.60.0); the loaded engine does not export "
                f"them. Install a compatible libwirelog or set WIRELOG_LIB to one."
            )

    def _column_types(self, relation: str) -> tuple[ColumnType, ...]:
        """Logical column types for `relation`, read from the program schema.

        Raises `ExecError` if the relation is undeclared, or if it declares
        an `inline` compound column - those spread one logical column over
        several physical lanes, and this wrapper only builds the flat
        one-lane-per-column descriptor.
        """
        schema = self._program.schema(relation)
        if schema is None:
            raise ExecError(f"no schema for relation: {relation!r}")
        for index, column in enumerate(schema.columns):
            if column.compound_kind == CompoundKind.INLINE:
                raise ExecError(
                    f"relation {relation!r} column {index} ({column.name!r}) is an "
                    "inline compound; typed insert/remove supports only relations "
                    "whose logical columns map one-to-one onto physical lanes"
                )
        return tuple(column.type for column in schema.columns)

    def _build_typed_rows(
        self, rows: Sequence[TypedRow], types: tuple[ColumnType, ...]
    ) -> tuple[Any, int, list[Any]]:
        """Build the `TypedRowStruct` array and everything it points at.

        ctypes does retain the backing arrays: assigning the struct into
        an array element bumps their refcount through `_objects`, which
        is observable as `sys.getrefcount` going 1 -> 2. They are also
        returned in an explicit keep-alive list so the guarantee rests on
        a reference this code holds rather than on that implementation
        detail of ctypes.
        """
        ncols = len(types)
        type_codes = (ctypes.c_uint32 * ncols)(*(int(t) for t in types))
        lane_offsets = (ctypes.c_uint32 * ncols)(*range(ncols))
        keepalive: list[Any] = [type_codes, lane_offsets]

        # Materialize once. A `Sequence` whose `__len__` disagrees between
        # the sizing here and the count handed to C - a hostile `__len__`,
        # or a list another thread appends to mid-call - would make wirelog
        # read past the end of this array.
        materialized = list(rows)
        array = (TypedRowStruct * len(materialized))()
        for i, row in enumerate(materialized):
            if len(row) != ncols:
                raise ValueError(
                    f"row {i} has {len(row)} cols, expected {ncols} from the " f"relation schema"
                )
            lanes = (ctypes.c_uint64 * ncols)()
            for j, value in enumerate(row):
                lanes[j] = encode_lane(value, types[j])
            keepalive.append(lanes)
            array[i] = TypedRowStruct(
                struct_size=TYPED_ROW_STRUCT_SIZE,
                abi_version=TYPED_ROW_ABI_VERSION,
                reserved=0,
                logical_ncols=ncols,
                physical_nlanes=ncols,
                physical_stride=ncols,
                types=type_codes,
                lane_offsets=lane_offsets,
                physical_types=type_codes,
                lanes=lanes,
            )
        return array, len(materialized), keepalive

    @staticmethod
    def _raise_typed_error(relation: str, err: TypedErrorStruct, buf: Any) -> None:
        engine_message = buf.value.decode("utf-8", "replace") if buf.value else None
        row_index = None if err.row_index == TYPED_ERROR_NO_INDEX else int(err.row_index)
        column = None if err.logical_col == TYPED_ERROR_NO_INDEX else int(err.logical_col)
        try:
            code_name = TypedErrorCode(err.code).name
        except ValueError:  # a code this build of PyreWire does not know
            code_name = f"UNKNOWN({err.code})"

        where = f"relation {relation!r}"
        if row_index is not None:
            where += f", row {row_index}"
        if column is not None:
            where += f", column {column}"
        detail = f": {engine_message}" if engine_message else ""
        raise TypedRowError(
            f"typed row rejected ({code_name}) - {where}{detail}",
            typed_code=int(err.code),
            row_index=row_index,
            column=column,
            engine_message=engine_message,
        )

    def _typed_iud(self, relation: str, rows: Sequence[TypedRow], fn: Any) -> None:
        if not rows:
            return
        types = self._column_types(relation)
        # `nrows` comes from what was actually built, never from a second
        # `len(rows)`: the two can disagree, and C would read the gap.
        array, nrows, keepalive = self._build_typed_rows(rows, types)
        if not nrows:
            return
        buf = ctypes.create_string_buffer(TYPED_ERROR_MESSAGE_CAPACITY)
        err = TypedErrorStruct(
            struct_size=TYPED_ERROR_STRUCT_SIZE,
            code=int(TypedErrorCode.NONE),
            row_index=TYPED_ERROR_NO_INDEX,
            logical_col=TYPED_ERROR_NO_INDEX,
            message=ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)),
            message_capacity=TYPED_ERROR_MESSAGE_CAPACITY,
        )
        with self._serialize():
            rc = fn(
                self._handle,
                relation.encode("utf-8"),
                array,
                ctypes.c_uint32(nrows),
                ctypes.byref(err),
            )
        del keepalive  # the arrays had to stay referenced across the call above
        if rc != 0:
            if err.code != int(TypedErrorCode.NONE):
                self._raise_typed_error(relation, err, buf)
            check(rc)

    def insert_typed(self, relation: str, rows: Sequence[TypedRow]) -> None:
        """Batched insert that preserves FLOAT columns.

        Column types come from the relation's declaration in the borrowed
        program, so rows are plain Python values in declaration order:

            session.insert_typed("sample", [(1, 2.5), (2, 3.5)])

        `-0.0` and `+0.0` canonicalize to the same `+0.0` on ingress, so
        rows differing only in a float's sign of zero collapse to one.
        NaN and the infinities are rejected by the engine, not stored:
        they raise `TypedRowError` with code `VALUE` and the message
        `non-finite float`. The batch is validated as a whole before any
        of it is applied, so a rejected row leaves nothing behind.

        Raises:
            TypedRowError: wirelog rejected a row; the exception names the
                row and column.
            ExecError: the relation is undeclared, or declares an `inline`
                compound column.
            ValueError: a row's width disagrees with the schema, or an
                integer column was given a non-integral float or a value
                that does not fit in 64 bits.
            TypeError: a `str`, or a value that is neither integer-like
                nor float-like, appeared in a row.
            OverflowError: a value for a FLOAT column is too large to
                convert to a float.
        """
        _refuse_during_source_visit(self, "insert_typed")
        self._require_typed_row_api("insert_typed()")
        self._require_mode(_Mode.INCREMENTAL)
        self._typed_iud(relation, rows, LIB.wirelog_session_insert_typed)

    def remove_typed(self, relation: str, rows: Sequence[TypedRow]) -> None:
        """Like `insert_typed` but emits z-set decrements.

        A float retracts the row it was inserted with only if it encodes to
        the same lane bits, which is why `insert_typed`'s zero
        canonicalization matters here: removing `-0.0` retracts a row
        inserted as `+0.0`.

        Raises the same exceptions as `insert_typed`, before any row is
        removed.
        """
        _refuse_during_source_visit(self, "remove_typed")
        self._require_typed_row_api("remove_typed()")
        self._require_mode(_Mode.INCREMENTAL)
        self._typed_iud(relation, rows, LIB.wirelog_session_remove_typed)

    def snapshot_typed(self) -> list[tuple[str, tuple[LaneValue, ...]]]:
        """Materialize every derived relation with FLOAT columns decoded.

        On a program that declares a FLOAT column the untyped `snapshot()`
        does not return a distorted value - it raises `ExecError`, because
        the engine refuses to install an untyped tuple callback there at
        all. This decodes each column by its reported type: FLOAT to
        `float`, BOOL to `bool`, UINT32 / UINT64 unsigned, everything else
        signed.

        Commits the session to QUERY mode, exactly as `snapshot()` does.
        """
        _refuse_during_source_visit(self, "snapshot_typed")
        self._require_typed_row_api("snapshot_typed()")
        self._require_mode(_Mode.QUERY)
        # Through `CallbackHandle`, not a bare closure: a decode that
        # raises inside a raw ctypes callback is swallowed at the C
        # boundary, and this method would then return a short row set with
        # a WIRELOG_OK return code. The handle stashes the exception and
        # `drain()` re-raises it, which is the contract `_core.callbacks`
        # documents and the untyped `snapshot()` already follows.
        cb = CallbackHandle("typed_delta")
        try:
            with self._serialize():
                rc = call_c(
                    LIB.wirelog_session_snapshot_typed,
                    self._handle,
                    cb.fn,
                    cb.user_data,
                    stored=cb.take_error,
                )
            events = cb.drain()
            check(rc)
        finally:
            cb.close()
        return [(rel, vals) for _kind, rel, vals, _diff in events]

    def set_typed_delta_callback(
        self, fn: Callable[[str, tuple[LaneValue, ...], int], None] | None
    ) -> None:
        """Register a delta callback that decodes columns by type.

        wirelog REFUSES to install the untyped delta callback on a program
        whose schema carries a FLOAT column - `wirelog_session_set_delta_cb`
        returns `WIRELOG_ERR_EXEC` - so `set_delta_callback()` and `step()`
        are unusable there. This is the path such a session must take.

        `fn` is NOT invoked per row. Registering it arms the typed
        trampoline, and the events it buffers are returned by
        `step_typed()`; `fn` itself is only stored. That mirrors the
        untyped `set_delta_callback`, which does not dispatch to its
        callable either - `EasySession.step` is the one place a
        user callable is called per event. Read the return value of
        `step_typed()` rather than expecting `fn` to fire.

        Passing `None` clears the callback.
        """
        _refuse_during_source_visit(self, "set_typed_delta_callback")
        self._require_typed_row_api("set_typed_delta_callback()")
        self._require_mode(_Mode.INCREMENTAL)
        if fn is None:
            if self._delta_cb is not None:
                self._clear_delta_cb()
            return
        self._check_usable()  # before the callback is touched
        if self._delta_cb is None or self._delta_cb.kind != "typed_delta":
            if self._delta_cb is not None:
                self._clear_delta_cb()
            cb = CallbackHandle("typed_delta")
            with self._serialize():
                rc = LIB.wirelog_session_set_typed_delta_cb(self._handle, cb.fn, cb.user_data)
            check(rc)
            self._delta_cb = cb  # only once wirelog has it
        self._delta_cb._state.user_fn = fn

    def step_typed(self) -> list[tuple[str, tuple[LaneValue, ...], int]]:
        """Drive one fixpoint step with typed delta decoding.

        The typed counterpart of `step()`: same `(relation, row, diff)`
        events, with FLOAT columns decoded as `float`. On a program that
        declares a FLOAT column this is the only one of the two that
        works - `step()` raises `ExecError`, because wirelog refuses to
        install the untyped delta callback there.

        An exception raised by a signal handler, such as Ctrl-C, is raised
        when wirelog returns. The session can still be used, but the delta of
        that step is lost.
        """
        _refuse_during_source_visit(self, "step_typed")
        self._require_typed_row_api("step_typed()")
        self._require_mode(_Mode.INCREMENTAL)
        self._check_usable()  # before the callback is touched
        if self._delta_cb is None or self._delta_cb.kind != "typed_delta":
            if self._delta_cb is not None:
                self._clear_delta_cb()
            cb = CallbackHandle("typed_delta")
            with self._serialize():
                rc = LIB.wirelog_session_set_typed_delta_cb(self._handle, cb.fn, cb.user_data)
            check(rc)
            self._delta_cb = cb  # only once wirelog has it
        cb = self._delta_cb
        with self._serialize():
            cb.reset()
            rc = call_c(LIB.wirelog_session_step, self._handle, stored=cb.take_error)
            events = cb.drain()
        check(rc)
        return [(rel, vals, diff) for _kind, rel, vals, diff in events]

    # --- zero-copy NumPy path (#22) ----------------------------------------

    def insert_batch(self, relation: str, rows: Any) -> None:
        """Batched insert that accepts a 2-D `int64` NumPy array (or any
        2-D sequence of ints). When the input is an ndarray that is
        already `int64` and C-contiguous, wirelog reads the buffer
        directly without copying. Any other array is converted, and the
        mask of a masked array is ignored.

        Raises:
            ValueError: a value does not fit in a signed 64-bit lane (NaN and
                the infinities never do), or the rows are not 2-D. No row is
                inserted.
        """
        _refuse_during_source_visit(self, "insert_batch")
        self._require_mode(_Mode.INCREMENTAL)
        self._batch_iud(relation, rows, LIB.wirelog_session_insert)

    def remove_batch(self, relation: str, rows: Any) -> None:
        """Like `insert_batch` but emits z-set decrements.

        Raises the same exceptions as `insert_batch`, before any row is
        removed.
        """
        _refuse_during_source_visit(self, "remove_batch")
        self._require_mode(_Mode.INCREMENTAL)
        self._batch_iud(relation, rows, LIB.wirelog_session_remove)

    def _batch_iud(self, relation: str, rows: Any, fn: Any) -> None:
        if _np is not None and isinstance(rows, _np.ndarray):
            # The base array, because a masked array hides cells from `min`
            # and `max`, and from `tolist`, that are still sent below.
            arr = _np.asarray(rows)
            if arr.ndim != 2:
                raise ValueError(f"rows ndarray must be 2-D, got ndim={arr.ndim}")
            if arr.dtype.kind in "OSTU":  # objects and text take the list path
                self._batch_iud(relation, arr.tolist(), fn)
                return
            _check_array_range(arr)
            if arr.dtype != _np.int64:
                arr = arr.astype(_np.int64, copy=False)
            if not arr.flags["C_CONTIGUOUS"]:
                arr = _np.ascontiguousarray(arr)
            nrows, ncols = arr.shape
            if nrows == 0:
                return
            buf = arr.ctypes.data_as(ctypes.POINTER(ctypes.c_int64))
            with self._serialize():
                rc = fn(
                    self._handle,
                    relation.encode("utf-8"),
                    buf,
                    ctypes.c_uint32(nrows),
                    ctypes.c_uint32(ncols),
                )
            check(rc)
            # Keep `arr` alive until after the FFI call returns. It is
            # local to this function, so this is implicit, but make the
            # invariant explicit for readers.
            del arr
            return
        # Fallback: list-of-lists path through the existing flattener.
        flat, nrows, ncols = self._flatten(rows)
        if not nrows:
            return
        with self._serialize():
            rc = fn(
                self._handle,
                relation.encode("utf-8"),
                flat,
                ctypes.c_uint32(nrows),
                ctypes.c_uint32(ncols),
            )
        check(rc)

    # --- step / snapshot / callbacks --------------------------------------

    def _clear_delta_cb(self) -> None:
        """Clear wirelog's pointer for whichever callback kind is armed.

        Either entry point would in fact disarm both: 0.60.0's
        `wirelog_session_set_delta_cb` nulls `typed_delta_cb`
        unconditionally, and its FLOAT-relation refusal is gated on a
        non-NULL callback, so a NULL clear is never rejected. Dispatching
        on the armed kind does not fix a live bug; it keeps this side from
        depending on that, since nothing in the public C contract promises
        one setter will keep clearing the other's slot.
        """
        cb = self._delta_cb
        if cb is None:
            return
        self._delta_cb = None  # first, so an interrupted call is not trusted
        try:
            with self._serialize():
                if cb.kind == "typed_delta":
                    rc = LIB.wirelog_session_set_typed_delta_cb(self._owned, OnTypedTupleFn(), None)
                else:
                    rc = LIB.wirelog_session_set_delta_cb(self._owned, OnDeltaFn(), None)
            check(rc)
        finally:
            cb.close()

    def set_delta_callback(self, fn: Callable[[str, tuple[int, ...], int], None] | None) -> None:
        """Register or clear the delta callback. The session enters
        INCREMENTAL mode on the first call."""
        _refuse_during_source_visit(self, "set_delta_callback")
        self._require_mode(_Mode.INCREMENTAL)
        if fn is None:
            if self._delta_cb is not None:
                self._clear_delta_cb()
            return
        # `kind` matters since the typed path landed: reusing a
        # "typed_delta" handle here would hand `OnTypedTupleFn` to
        # `wirelog_session_set_delta_cb`, which ctypes rejects with an
        # opaque ArgumentError after `user_fn` has already been clobbered.
        self._check_usable()  # before the callback is touched
        if self._delta_cb is None or self._delta_cb.kind != "delta":
            if self._delta_cb is not None:
                self._clear_delta_cb()
            cb = CallbackHandle("delta")
            with self._serialize():
                rc = LIB.wirelog_session_set_delta_cb(self._handle, cb.fn, cb.user_data)
            check(rc)
            self._delta_cb = cb  # only once wirelog has it
        self._delta_cb._state.user_fn = fn

    def step(self) -> list[tuple[str, tuple[int, ...], int]]:
        """Drive one fixpoint step. Returns `(relation, row, diff)` events
        that wirelog emitted for the delta callback during this step.

        An exception raised by a signal handler, such as Ctrl-C, is raised
        when wirelog returns. The session can still be used, but the delta of
        that step is lost.
        """
        _refuse_during_source_visit(self, "step")
        self._require_mode(_Mode.INCREMENTAL)
        self._check_usable()  # before the callback is touched
        if self._delta_cb is None or self._delta_cb.kind != "delta":
            if self._delta_cb is not None:
                self._clear_delta_cb()
            cb = CallbackHandle("delta")
            with self._serialize():
                rc = LIB.wirelog_session_set_delta_cb(self._handle, cb.fn, cb.user_data)
            check(rc)
            self._delta_cb = cb  # only once wirelog has it
        cb = self._delta_cb
        with self._serialize():
            cb.reset()
            rc = call_c(LIB.wirelog_session_step, self._handle, stored=cb.take_error)
            events = cb.drain()
        check(rc)
        return [(rel, vals, diff) for _kind, rel, vals, diff in events]

    def snapshot(self) -> list[tuple[str, tuple[int, ...]]]:
        """Forward every IDB tuple. Returns `(relation, row)` pairs.

        Commits the session to QUERY mode; subsequent `step()` calls
        raise `WirelogModeError`.
        """
        _refuse_during_source_visit(self, "snapshot")
        self._require_mode(_Mode.QUERY)
        cb = CallbackHandle("tuple")
        try:
            with self._serialize():
                rc = call_c(
                    LIB.wirelog_session_snapshot,
                    self._handle,
                    cb.fn,
                    cb.user_data,
                    stored=cb.take_error,
                )
            events = cb.drain()
            check(rc)
        finally:
            cb.close()
        return [(rel, vals) for _kind, rel, vals in events]

    def snapshot_arrays(self) -> dict[str, Any]:
        """Zero-copy snapshot variant returning `{relation: ndarray}` (#28).

        Each ndarray is `numpy.int64` and shape `(n_rows, n_cols)`.
        Numerical columns are returned as raw int64 — STRING columns
        carry intern ids, not text; reverse-decode via `seed_intern`
        beforehand if you need text.

        Raises `RuntimeError` if NumPy is not installed.
        """
        _refuse_during_source_visit(self, "snapshot_arrays")
        if _np is None:
            raise RuntimeError("snapshot_arrays requires NumPy; install with `pip install numpy`")
        self._require_mode(_Mode.QUERY)
        cb = CallbackHandle("tuple")
        try:
            with self._serialize():
                rc = call_c(
                    LIB.wirelog_session_snapshot,
                    self._handle,
                    cb.fn,
                    cb.user_data,
                    stored=cb.take_error,
                )
            events = cb.drain()
            check(rc)
        finally:
            cb.close()
        grouped: dict[str, list[tuple[int, ...]]] = {}
        for _kind, rel, vals in events:
            grouped.setdefault(rel, []).append(vals)
        out: dict[str, Any] = {}
        for rel, rows in grouped.items():
            if rows:
                out[rel] = _np.asarray(rows, dtype=_np.int64)
            else:
                out[rel] = _np.zeros((0, 0), dtype=_np.int64)
        return out

    # --- host source visit (#205) -----------------------------------------

    def source_visit(
        self,
        relation: str,
        visit: SourceRowVisitor,
        *,
        max_rows: int,
    ) -> SourceVisitResult:
        """Pass every host source row of `relation` to `visit`.

        Same contract as `EasySession.source_visit`: host source rows
        are the rows inserted (`insert`, `insert_batch`, ...) and not
        removed, never rows derived by rules; nothing is evaluated, no
        mode is committed, order is unspecified, and returning ``False``
        from `visit` stops the visit while any other value continues.
        Inside `visit`, every mutating, evaluating or closing method of
        this session raises `SourceQueryBusyError`.

        The advanced session has no forward intern API, so ``STRING``
        columns decode through `seed_intern` pairs first and fall back
        to wirelog's reverse lookup (`wirelog_session_symbol_text`) for
        any symbol in the program or session intern table; any remaining
        unknown id comes back as the raw ``int``. A typed batch that
        failed part-way makes its relation unsupported for the session's
        lifetime.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            visit: Row callback.
            max_rows: Maximum number of rows to visit (required; no
                default). ``0`` only succeeds on an empty relation.

        Returns:
            How many rows were visited and whether the visit completed.

        Raises:
            SourceQueryWorkLimitError: More than `max_rows` rows exist;
                ``exc.visited`` callbacks already ran.
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status.
            WirelogVersionError: libwirelog is older than 0.73.0.
            ExecError: The session or its program is closed.
        """
        _refuse_during_source_visit(self, "source_visit")
        bound = _validate_max_rows(max_rows)
        relation_b = _encode_relation(relation)
        if self._closed:
            raise ExecError("session is closed")
        _require_source_visit_api("Session.source_visit")
        schema = self._program.schema(relation)
        types = tuple(c.type for c in schema.columns) if schema is not None else ()
        ncols = _source_query_width(schema)
        intern = self._intern

        def decode(ids: tuple[int, ...]) -> tuple[object, ...]:
            out: list[object] = []
            for index, raw in enumerate(ids):
                if index < len(types) and types[index] == ColumnType.STRING:
                    try:
                        out.append(intern.lookup(raw))
                    except WirelogInternError:
                        out.append(int(raw))
                else:
                    out.append(int(raw))
            return tuple(out)

        return _run_source_visit(
            self,
            LIB.wirelog_session_source_visit,
            relation,
            relation_b,
            ncols,
            bound,
            decode,
            visit,
        )

    def source_rows(self, relation: str, *, max_rows: int) -> list[tuple[object, ...]]:
        """Return every host source row of `relation`, decoded.

        Collects `source_visit`; see it for what counts as a source row
        and how ``STRING`` columns decode. Raises
        `SourceQueryWorkLimitError` (and returns nothing partial) if the
        relation holds more than `max_rows` source rows.
        """
        _refuse_during_source_visit(self, "source_rows")
        rows: list[tuple[object, ...]] = []
        self.source_visit(relation, rows.append, max_rows=max_rows)
        return rows

    # --- host source inspection (#208) ------------------------------------

    _SOURCE_PREFIX = "wirelog_session_"

    def _probe_lane(self, value: object, context: _ProbeContext) -> int | None:
        """Encode one probe value: ``str`` is looked up, anything else
        must be an integer (`operator.index`)."""
        if isinstance(value, str):
            return _source_lookup(self, value, context)
        try:
            lane = operator.index(value)  # type: ignore[arg-type]
        except TypeError:
            raise TypeError(
                f"unsupported row value type: {type(value).__name__} "
                f"(expected an int, or a str to look up)"
            ) from None
        return check_int64(int(lane))

    def _declared_width(self, relation: str) -> int:
        return _source_query_width(self._program.schema(relation))

    def source_count(self, relation: str, row: Sequence[object], *, max_rows: int) -> int:
        """Count the host source occurrences of `row` in `relation`.

        Same contract as `EasySession.source_count`. Values are int64
        lanes as `insert` takes them (``STRING`` columns as intern ids),
        except that a ``str`` is looked up in the program's intern
        table (shared by every session of the same `Program`) without
        interning it; an id that is not interned is ``INVALID_ARGUMENT``.
        A ``str`` on an ``int64`` column stands for its intern id, with
        the caveat described in `EasySession.source_count`.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            row: One value per declared column.
            max_rows: Maximum number of source rows to examine
                (required).

        Returns:
            The number of source occurrences equal to `row`.

        Raises:
            SourceQueryWorkLimitError: The source holds more than
                `max_rows` rows.
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status.
            TypeError: `row` is a bare string, or holds a value that is
                neither an int nor a ``str``.
            ValueError: `row` is empty, or an int does not fit in int64.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session or its program is closed.
        """
        return _run_source_count(self, relation, row, max_rows, self._probe_lane)

    def source_key_exists(self, relation: str, key: object, *, max_rows: int) -> bool:
        """Report whether a host source row of `relation` has `key` first.

        Same contract as `EasySession.source_key_exists`; `key` encodes
        like a value of `source_count`.

        Args:
            relation: A user-declared relation whose columns are all
                ``int64`` or ``symbol``/``string``.
            key: Value of the first column.
            max_rows: Maximum number of source rows to examine
                (required).

        Returns:
            True when some source row has `key` in its first column.

        Raises:
            SourceQueryWorkLimitError: `max_rows` rows were examined
                without a match and more remain.
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status.
            TypeError: `key` is neither an int nor a ``str``.
            ValueError: An int `key` does not fit in int64.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session or its program is closed.
        """
        return _run_source_key_exists(
            self,
            relation,
            key,
            max_rows,
            self._probe_lane,
            lambda: self._declared_width(relation),
        )

    def source_validate(self, relation: str, ncols: int | None = None) -> None:
        """Check that `relation` can be inspected at `ncols` columns.

        Same contract as `EasySession.source_validate`.

        Args:
            relation: Relation name.
            ncols: The width to check; defaults to the declared width.

        Raises:
            SourceQueryUnsupportedError: Unsupported column types, a
                zero-width relation, inline facts for the relation, or
                session state.
            SourceQueryUnknownRelationError: Undeclared, private or
                engine-generated relation.
            SourceQueryBusyError: Called from inside a visit callback.
            SourceQueryError: Any other non-OK status.
            TypeError: `ncols` is not an int.
            ValueError: `ncols` is outside ``1 .. 2**32 - 1``.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session or its program is closed.
        """
        _run_source_validate(self, relation, ncols, lambda: self._declared_width(relation))

    def lookup_symbol(self, text: str) -> int | None:
        """Return the intern id of `text`, or None, without interning it.

        Reads the program's intern table, which holds the symbols of
        the program's inline facts and is shared by every session of
        the same `Program`; `seed_intern` only fills a Python-side
        decode cache and is not consulted. A `step` whose rules build
        strings can intern new ones, so a miss holds only until then.

        Args:
            text: Symbol text.

        Returns:
            The id, or None when `text` is not interned.

        Raises:
            SourceQueryBusyError: Called from inside a visit callback.
            TypeError: `text` is not a ``str``.
            ValueError: `text` holds a NUL or cannot be encoded as UTF-8.
            WirelogVersionError: libwirelog is older than 0.72.0.
            ExecError: The session or its program is closed.
        """
        return _run_lookup_symbol(self, text)

    def symbol_text(self, sym_id: int) -> str | None:
        """Return the text for an interned symbol id, or None if not found.

        Reads the session's intern table without interning anything or
        triggering evaluation. Safe to call from inside delta, snapshot,
        and `source_visit` callbacks. Copies the C string into an owned
        Python ``str`` before returning.

        Args:
            sym_id: Signed 64-bit symbol id.

        Returns:
            The symbol text (including ``""`` if interned), or ``None`` if
            `sym_id` is unknown, negative, or out of range.

        Raises:
            TypeError: `sym_id` is a ``bool`` or not an integer.
            ValueError: `sym_id` is outside signed 64-bit integer range.
            WirelogVersionError: libwirelog is older than 0.74.0.
            ExecError: The session or its program is closed.
        """
        return _run_symbol_text(self, sym_id)

    # --- compounds ---------------------------------------------------------

    def make_compound(self, functor: str, args: Sequence[CompoundArg]) -> Compound:
        """Allocate a session-local compound.

        Every argument is checked before wirelog is called, so a refused
        argument creates no compound. See `CompoundArg` for the rules.

        Args:
            functor: The compound's functor name.
            args: The compound's arguments.

        Returns:
            The compound. It becomes invalid when this session is closed.

        Raises:
            ValueError: An argument's type is FLOAT or unknown, or its
                value does not fit in the 64-bit lane of its type, or is a
                float that does not name an exactly representable integer.
            TypeError: An argument's value is a `str` or `bytes`, or is
                neither integer-like nor float-like.
        """
        _refuse_during_source_visit(self, "make_compound")
        h = _make_compound_call(
            LIB.wirelog_session_make_compound,
            self._handle,
            functor,
            args,
            self._serialize(),
        )
        c = Compound(self, functor, len(args), h)
        self._compounds.append(c)
        return c

    # --- lifecycle ---------------------------------------------------------

    @property
    def program(self) -> Program:
        return self._program

    def close(self) -> None:
        """Destroy the session. The borrowed `Program` is NOT closed —
        the caller still owns it. Safe to call after the program was
        closed, which frees wirelog's program if no other session or
        executor still uses it."""
        if self._freed:
            return
        _refuse_during_source_visit(self, "close")
        with self._lock if self._lock is not None else _NullCM():
            self._closed = True  # first, so an interrupted close() refuses further calls
            for c in self._compounds:
                c.invalidate()
            self._compounds.clear()
            if self._delta_cb is not None:
                # Clear wirelog's pointer before tearing the slot down,
                # through the entry point matching the armed kind. See
                # `_clear_delta_cb` for why that is insurance rather than
                # a fix.
                try:
                    self._clear_delta_cb()
                except Exception:
                    if self._delta_cb is not None:
                        self._delta_cb.close()
                        self._delta_cb = None
            self._owned.free()
            # Only now may another thread skip the lock: the C call is over.
            self._freed = True

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    # --- internals ---------------------------------------------------------

    def _serialize(self) -> Any:
        return self._lock if self._lock is not None else _NullCM()

    def _require_mode(self, want: _Mode) -> None:
        if self._mode == _Mode.UNSET:
            self._mode = want
            return
        if self._mode != want:
            raise WirelogModeError(
                f"session is in {self._mode.name} mode; "
                f"{want.name} operation rejected. Close and reopen the "
                "session to switch modes."
            )


__all__ = ["EasySession", "Session", "SourceVisitResult"]
