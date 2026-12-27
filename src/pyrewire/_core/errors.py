# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Typed exception hierarchy for wirelog error codes.

Every wirelog C entry point that can fail returns `wirelog_error_t`
(`int`). The `check(rc)` helper converts a non-OK code into the matching
typed Python exception so high-level callers can do
`except CompoundBusyError: retry()` without inspecting integer codes.

Several exception classes have no wirelog `wirelog_error_t` counterpart:

- `WirelogVersionError` is raised when the loaded libwirelog is missing
  an optional capability/symbol required by a PyreWire API (e.g.
  ``Program.relation_ir`` requires ``wirelog_program_get_relation_ir``,
  added in wirelog#860 / > 0.41.0).  It is NOT produced by ``check()``.
- `WirelogModeError` is raised by session classes when an operation is
  attempted in the wrong session mode (step/snapshot/query); the session
  must be closed and reopened to switch modes.  It is NOT produced by
  ``check()``.
- `WirelogInternError` is raised when interning a string or a
  reverse-intern lookup fails.
- `SourceQueryError` and its subclasses report a non-OK
  `wirelog_source_query_status_t` from the host source inspection calls
  (#205). That status is a separate numeric namespace from
  `wirelog_error_t`, so `raise_for_source_status()` maps it and
  ``check()`` / ``error_string()`` are never used for it.

`error_string(rc)` prefers `LIB.wirelog_error_string` (exported since
semantic-reasoning/wirelog#841). If the symbol is missing (pre-#841
builds), it falls back to a PyreWire-side text table indexed by
`ErrorCode`. The fallback is kept indefinitely as a forward-compat
net.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from typing import Any, TypeVar

from .._ffi import LIB
from .._ffi._enums import ErrorCode, SourceQueryStatus

_E = TypeVar("_E", bound=BaseException)


def _rebuild_error(cls: type[_E], args: tuple[Any, ...]) -> _E:
    """Recreate an exception without calling its ``__init__``.

    Used by `WirelogError.__reduce__`. ``BaseException.__new__`` sets
    ``args``; the instance attributes are restored afterwards from the
    pickled state. Pickles refer to this function by its qualified name,
    so renaming or removing it breaks loading pickles written before.
    """
    return cls.__new__(cls, *args)


class WirelogError(Exception):
    """Base class for every wirelog-originated error.

    Every subclass can be pickled and copied, so an error raised in a
    ``multiprocessing`` or ``ProcessPoolExecutor`` worker reaches the
    parent intact: the type, ``args`` and every instance attribute
    (``status``, ``relation``, ``typed_code``, ... and ``__notes__``)
    are kept. As with any pickled exception, ``__traceback__``,
    ``__cause__`` and ``__context__`` are not.

    ``code`` is the subclass's ``wirelog_error_t`` value. An error that
    ``check()`` raises for a value PyreWire does not map is a base
    ``WirelogError`` whose ``code`` is that raw value; any other base
    instance keeps ``ErrorCode.UNKNOWN`` (255).
    """

    code: int = int(ErrorCode.UNKNOWN)

    def __reduce__(self) -> tuple[Any, ...]:
        # The default reduction calls ``type(self)(*self.args)``, which
        # fails for subclasses with required keyword-only arguments
        # (`SourceQueryError`, `TypedRowError`). Rebuild without
        # ``__init__`` and restore the attributes from ``__dict__``.
        return (_rebuild_error, (type(self), self.args), self.__dict__)


class ParseError(WirelogError):
    """Raised when the wirelog parser rejects a program (``WIRELOG_ERR_PARSE``, code 1).

    The optional attributes ``line``, ``column``, and ``source`` are
    populated on a best-effort basis.  They are usually ``None`` unless the
    error was raised from file parsing via ``Program.from_file``; string
    parsing via ``Program.from_string`` does not populate them.

    Attributes:
        line: 1-based line number where the parse error occurred, or
            ``None`` if unavailable.
        column: 1-based column number where the parse error occurred, or
            ``None`` if unavailable.
        source: Path to the source file being parsed, or ``None`` if
            unavailable.
    """

    code = int(ErrorCode.PARSE)

    def __init__(
        self,
        message: str,
        *,
        line: int | None = None,
        column: int | None = None,
        source: str | None = None,
    ) -> None:
        super().__init__(message)
        self.line = line
        self.column = column
        self.source = source


class InvalidIRError(WirelogError):
    """Raised when the program's IR fails structural validation (``WIRELOG_ERR_INVALID_IR``,
    code 2).

    Produced by ``check()`` when the C engine rejects a compiled IR before
    execution begins.  Typically indicates a bug in rule compilation or a
    corrupted program handle.
    """

    code = int(ErrorCode.INVALID_IR)


class ExecError(WirelogError):
    """Catch-all error for runtime failures in the wirelog engine (``WIRELOG_ERR_EXEC``,
    code 3).

    This is the broadest error class in PyreWire.  Beyond engine execution
    failures it is also raised directly (without going through ``check()``)
    for a variety of precondition violations:

    - **Invalid arguments** — e.g. an unknown or undeclared relation name
      (``session.py``, ``program.py``).
    - **Closed or null handles** — operations attempted on a closed
      ``BatchProgram`` or ``Result``, or a NULL handle returned by the C
      library (``batch.py``, ``session.py``).
    - **Missing / unknown relations** — schema lookups that find no entry
      for the requested relation (``program.py``, ``session.py``).
    - **Wirelog call failures** — when the C call returns
      ``WIRELOG_ERR_EXEC``.

    ``ExecError`` does not catch every engine error: a memory budget
    refusal raises ``MemoryBudgetError`` and an evaluation that reaches
    the iteration limit raises ``IterationLimitError``. To catch every
    wirelog error, catch ``WirelogError``; for finer control catch the
    more specific subclasses (``ParseError``, ``InvalidIRError``, etc.)
    first.
    """

    code = int(ErrorCode.EXEC)


class TypedRowError(ExecError):
    """Raised when `wirelog_session_insert_typed` / `remove_typed` rejects a row.

    A subclass of `ExecError` so existing `except ExecError` handlers keep
    working, but it carries what the generic path throws away: which row
    and column the engine objected to, and its own bounded diagnostic.

    Attributes:
        typed_code: The `TypedErrorCode` wirelog reported - `DESCRIPTOR`
            (the descriptor is malformed), `SCHEMA` (it disagrees with the
            relation) or `VALUE` (a lane holds an unrepresentable value).
        row_index: Index of the offending row within the batch, or `None`
            when the engine reported no specific row.
        column: Logical column index within that row, or `None` when the
            engine reported no specific column.
        engine_message: wirelog's own message, or `None` if it supplied none.
    """

    def __init__(
        self,
        message: str,
        *,
        typed_code: int,
        row_index: int | None = None,
        column: int | None = None,
        engine_message: str | None = None,
    ) -> None:
        super().__init__(message)
        self.typed_code = typed_code
        self.row_index = row_index
        self.column = column
        self.engine_message = engine_message


class WirelogMemoryError(WirelogError):
    """Raised when the wirelog engine cannot allocate memory (``WIRELOG_ERR_MEMORY``,
    code 4).

    This class is intentionally **not** a subclass of the built-in
    ``MemoryError``.  Subclassing ``MemoryError`` can interact badly with
    the CPython interpreter's low-memory handling and recursion-limit
    machinery, producing hard-to-diagnose crashes.  Callers that need to
    catch both should list them explicitly:
    ``except (WirelogMemoryError, MemoryError)``.

    ``MemoryBudgetError`` (code 8) is a subclass, so this class also
    catches refusals by the managed-memory budget. Check the type, or
    ``code``, to tell an allocation failure from a budget refusal.
    """

    code = int(ErrorCode.MEMORY)


class MemoryBudgetError(WirelogMemoryError):
    """Raised when the managed-memory budget refuses a request
    (``WIRELOG_ERR_MEMORY_BUDGET``, code 8).

    wirelog 0.74.0 returns this code from evaluation, session creation,
    inserts and removes, ``make_compound``, CSV fact loading, and loading
    inline facts and ``.input`` files when a ``BatchProgram`` creates its
    executor, in many places that returned ``WIRELOG_ERR_MEMORY``,
    ``WIRELOG_ERR_EXEC`` or ``WIRELOG_ERR_IO`` before.

    The budget applies to each wirelog session separately, not to the
    process; a ``BatchProgram``'s results count against its budget until
    they are closed. It comes from the ``WIRELOG_MEMORY_BUDGET``
    environment variable when it is set, and otherwise from the smaller
    of the cgroup memory limit and ``RLIMIT_AS``. A retry needs earlier
    results of the same ``BatchProgram`` closed, less demand from that
    session (less input, or a smaller program) or a larger budget.
    Closing other sessions or programs, or freeing system memory, does
    not help.

    A subclass of ``WirelogMemoryError``, so existing
    ``except WirelogMemoryError`` handlers catch it. Handlers that caught
    ``ExecError`` for these calls, or ``WirelogIOError`` for ``.input``
    file loading and ``load_facts_from_csv``, do not.
    """

    code = int(ErrorCode.MEMORY_BUDGET)


class WirelogIOError(WirelogError):
    """Raised when an I/O operation fails (``WIRELOG_ERR_IO``, code 5).

    Raised by ``BatchProgram`` when an I/O adapter's ``read`` or ``validate``
    fails.  The message names the adapter, the relation and the reason, and
    ``__cause__`` is the adapter's exception.

    Raised directly (without going through ``check()``) by the I/O adapter
    registry in ``io_adapter.py`` when ``wirelog_io_register_adapter`` or
    ``wirelog_io_unregister_adapter`` returns a non-zero code.  It is also
    reachable via ``check()`` if the C engine returns code 5 for other I/O
    failures.
    """

    code = int(ErrorCode.IO)


class CompoundSaturatedError(WirelogError):
    """Raised when the compound arena's epoch counter is exhausted
    (``WIRELOG_ERR_COMPOUND_SATURATED``, code 6).

    Corresponds to an ``ENOSPC``-style condition: the arena has no more
    epoch slots available and cannot accept new compounds.  This error is
    **not retryable** — the session must be closed and reopened to obtain a
    fresh arena.  See ``docs/semantics/compounds.md`` for the epoch
    lifetime model.
    """

    code = int(ErrorCode.COMPOUND_SATURATED)


class CompoundBusyError(WirelogError):
    """Raised when another worker holds the compound arena epoch
    (``WIRELOG_ERR_COMPOUND_BUSY``, code 7).

    Corresponds to an ``EBUSY``-style condition: the arena epoch is
    currently owned by a concurrent writer.  This error is **transient** —
    callers should retry the operation with an appropriate backoff strategy
    rather than propagating or aborting.
    """

    code = int(ErrorCode.COMPOUND_BUSY)


class IterationLimitError(WirelogError):
    """Raised when an evaluation reaches wirelog's fixed iteration limit
    before it converges (``WIRELOG_ERR_ITERATION_LIMIT``, code 9).

    ``BatchProgram.evaluate``, ``EasySession.snapshot`` and ``step``, and
    ``Session.snapshot`` and ``step`` (and their typed and array forms)
    can raise it, as can their async counterparts. A capped snapshot
    delivers no rows and a capped step reports no delta. The inserted
    input stays pending, so calling again unchanged reaches the same
    limit: remove input or change the program first. A capped step also
    gives up the delta baseline: on a session that had already completed
    an evaluation, the next step that completes reports no delta, so
    rebuild state kept from deltas in a fresh session.
    """

    code = int(ErrorCode.ITERATION_LIMIT)


# --- PyreWire-only exception types -----------------------------------------


class WirelogVersionError(WirelogError):
    """Raised when the loaded libwirelog is missing an optional capability
    required by a PyreWire API.

    This exception has no wirelog C counterpart and is never produced by
    ``check()``.  It acts as a capability/symbol gate: if libwirelog does not
    export a symbol that a PyreWire API requires, that API raises this error
    rather than crashing.  For example, ``Program.relation_ir`` requires
    ``wirelog_program_get_relation_ir`` (added in wirelog#860, > 0.41.0) and
    raises ``WirelogVersionError`` against older libwirelog builds that lack
    it.

    Note: the loader's minimum-version check (``_ffi/_loader.py``) raises a
    plain ``Exception`` subclass (``_loader.WirelogVersionError``), not this
    class.
    """


class WirelogModeError(WirelogError):
    """Raised by session classes when an operation is rejected due to session
    mode exclusivity.

    This exception has no wirelog C counterpart and is never produced by
    ``check()``.  A session commits to a single mode (step, snapshot, or
    query) on its first mode-specific operation.  Any subsequent call that
    requires a different mode raises this error.  To switch modes, close the
    current session and open a new one.
    """


class WirelogInternError(WirelogError):
    """Raised when interning a string or reverse-mapping a symbol id fails.

    This exception has no wirelog C counterpart and is never produced by
    ``check()``. It is raised when forward interning fails (for example
    ``InternTable.intern``, ``EasySession.intern``, or
    ``IOContext.intern_string`` when wirelog returns a negative result, or
    calling ``intern`` on an advanced ``Session``), or when a numeric
    symbol id cannot be reverse-mapped by ``InternTable.lookup``.
    """


class SourceQueryError(WirelogError):
    """Raised when a host source inspection call returns a non-OK status.

    A failure is never an answer: in particular it never means the
    relation is empty. The authoritative field is ``status``; the
    inherited ``code`` stays ``ErrorCode.UNKNOWN`` because source-query
    statuses are not ``wirelog_error_t`` values.

    Statuses without a dedicated subclass (``INVALID_ARGUMENT``,
    ``OVERFLOW``, ``MEMORY``, ``INITIALIZATION_FAILED``,
    ``INTERNAL_ERROR``, or a value this PyreWire does not know) raise
    this base class.

    Attributes:
        status: The ``SourceQueryStatus``, or the raw ``int`` when the
            value is not a known member.
        relation: The relation the call named, or ``""`` for a direct
            symbol lookup. A session-wide status such as ``BUSY`` still
            carries it, without implying the relation caused it.
        visited: Number of row callbacks that already ran before the
            failure (0 unless the call was a visit stopped by
            ``WORK_LIMIT``).
        max_rows: The row bound the call was given, or ``None`` when the
            error was raised before any bound applied.
    """

    def __init__(
        self,
        message: str,
        *,
        status: SourceQueryStatus | int,
        relation: str,
        visited: int = 0,
        max_rows: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.relation = relation
        self.visited = visited
        self.max_rows = max_rows


class SourceQueryUnknownRelationError(SourceQueryError):
    """Raised for ``SOURCE_QUERY_UNKNOWN_RELATION``: the relation is not
    declared, or it is private or engine-generated (a name starting with
    ``$`` or ``__``)."""


class SourceQueryUnsupportedError(SourceQueryError):
    """Raised for ``SOURCE_QUERY_UNSUPPORTED``: the relation or session is
    outside the inspected subset.

    Typical causes are a column that is not scalar ``int64`` or
    ``symbol``/``string`` (for example a ``float``), a zero-width relation
    (``.decl z()``), inline facts for the relation in the program, or a
    session with sealed or cold input.
    """


class SourceQueryBusyError(SourceQueryError):
    """Raised for ``SOURCE_QUERY_BUSY``, and by PyreWire itself when a
    session operation is attempted from inside a source visit callback.

    wirelog reserves the session while a visit callback runs: nested
    inspection is refused, mutation and evaluation are refused, and
    closing the session there would abort the process. PyreWire refuses
    those calls before they reach the C library.
    """


class SourceQueryWorkLimitError(SourceQueryError):
    """Raised for ``SOURCE_QUERY_WORK_LIMIT``: answering needs more source
    rows than ``max_rows`` allows.

    For a visit, ``visited`` callbacks (equal to ``max_rows``) already
    ran. The visit is not resumable; call again with a larger bound.
    """


_SOURCE_STATUS_TO_CLS: dict[int, type[SourceQueryError]] = {
    int(SourceQueryStatus.UNKNOWN_RELATION): SourceQueryUnknownRelationError,
    int(SourceQueryStatus.UNSUPPORTED): SourceQueryUnsupportedError,
    int(SourceQueryStatus.BUSY): SourceQueryBusyError,
    int(SourceQueryStatus.WORK_LIMIT): SourceQueryWorkLimitError,
}


def raise_for_source_status(
    status: int,
    *,
    relation: str,
    visited: int,
    max_rows: int | None,
    operation: str = "visit",
    detail: str | None = None,
) -> None:
    """Raise the matching `SourceQueryError` if `status` is not OK.

    The message is built from the status name, never from
    ``error_string()``, whose table is indexed by ``wirelog_error_t``.

    Args:
        status: Raw ``wirelog_source_query_status_t`` value.
        relation: Relation the call named (``""`` for a symbol lookup).
        visited: Callbacks that ran (always 0 outside a visit).
        max_rows: The row bound passed, or None.
        operation: The source query that failed: ``"visit"`` (the
            default), ``"source_count"``, ``"source_key_exists"``,
            ``"source_validate"`` or ``"lookup_symbol"``.
        detail: Optional context appended to the message in
            parentheses, after every other part, for example which step
            of `operation` failed. ``None`` leaves the message unchanged.
    """
    raw = int(status)
    if raw == int(SourceQueryStatus.OK):
        return
    try:
        known: SourceQueryStatus | int = SourceQueryStatus(raw)
        name = SourceQueryStatus(raw).name
    except ValueError:
        known = raw
        name = f"status {raw}"
    cls = _SOURCE_STATUS_TO_CLS.get(raw, SourceQueryError)
    if operation == "visit":
        message = f"source query on {relation!r} failed: {name}"
    elif relation:
        message = f"{operation} on {relation!r} failed: {name}"
    else:
        message = f"{operation} failed: {name}"
    if raw == int(SourceQueryStatus.WORK_LIMIT):
        if operation == "visit":
            message += f" (max_rows={max_rows}, visited={visited}; the visit is not resumable)"
        else:
            message += f" (max_rows={max_rows}; call again with a larger bound)"
    if detail is not None:
        message += f" ({detail})"
    raise cls(message, status=known, relation=relation, visited=visited, max_rows=max_rows)


# --- Error-code mapping -----------------------------------------------------

_CODE_TO_CLS: dict[int, type[WirelogError]] = {
    int(ErrorCode.PARSE): ParseError,
    int(ErrorCode.INVALID_IR): InvalidIRError,
    int(ErrorCode.EXEC): ExecError,
    int(ErrorCode.MEMORY): WirelogMemoryError,
    int(ErrorCode.IO): WirelogIOError,
    int(ErrorCode.COMPOUND_SATURATED): CompoundSaturatedError,
    int(ErrorCode.COMPOUND_BUSY): CompoundBusyError,
    int(ErrorCode.MEMORY_BUDGET): MemoryBudgetError,
    int(ErrorCode.ITERATION_LIMIT): IterationLimitError,
}

_FALLBACK_TEXT: dict[int, str] = {
    int(ErrorCode.OK): "OK",
    int(ErrorCode.PARSE): "parse error",
    int(ErrorCode.INVALID_IR): "invalid IR",
    int(ErrorCode.EXEC): "execution error",
    int(ErrorCode.MEMORY): "out of memory",
    int(ErrorCode.IO): "I/O error",
    int(ErrorCode.COMPOUND_SATURATED): "compound arena saturated",
    int(ErrorCode.COMPOUND_BUSY): "compound arena busy",
    int(ErrorCode.MEMORY_BUDGET): "memory budget exhausted",
    int(ErrorCode.ITERATION_LIMIT): "iteration limit reached",
    int(ErrorCode.UNKNOWN): "unknown error",
}


def _load_error_string_fn() -> ctypes._FuncPointer | None:
    """Resolve `wirelog_error_string` once if available; None otherwise.

    Returns None against pre-#841 builds so callers fall back to the
    local text table.
    """
    try:
        fn = LIB.wirelog_error_string
    except AttributeError:
        return None
    fn.restype = ctypes.c_char_p
    fn.argtypes = [ctypes.c_int]
    return fn


_C_INT_MIN = -(2**31)
_C_INT_MAX = 2**31 - 1

_ERROR_STRING_FN = _load_error_string_fn()


def error_string(rc: int) -> str:
    """Return a human-readable description for `rc`.

    Prefers `LIB.wirelog_error_string(rc)` when available and `rc` fits
    in a signed 32-bit C `int`; otherwise falls back to a fixed
    PyreWire-side table (avoiding ctypes `c_int` wraparound). Never raises.
    """
    code = int(rc)
    if _ERROR_STRING_FN is not None and _C_INT_MIN <= code <= _C_INT_MAX:
        try:
            raw = _ERROR_STRING_FN(code)
        except Exception:
            raw = None
        if raw:
            return raw.decode("utf-8", errors="replace")  # type: ignore[no-any-return]
    return _FALLBACK_TEXT.get(code, f"wirelog_error_t={code}")


def _load_error_name_fn() -> Callable[[int], bytes | None] | None:
    """Resolve `wirelog_error_name` once if available; None otherwise.

    Uses a private prototype so the shared `LIB` handle keeps its default
    attributes.
    """
    proto = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_int)
    try:
        return proto(("wirelog_error_name", LIB))
    except AttributeError:
        return None


_ERROR_NAME_FN: Callable[[int], bytes | None] | None = _load_error_name_fn()


def _error_name(code: int) -> str | None:
    """Return wirelog's enumerator name for `code`, or None. Never raises.

    None when the symbol is missing, when the library does not define
    `code`, or when `code` does not fit a C ``int`` (it would wrap to a
    different code).
    """
    fn = _ERROR_NAME_FN
    if fn is None or not _C_INT_MIN <= code <= _C_INT_MAX:
        return None
    try:
        raw = fn(code)
    except Exception:
        return None
    if not raw:
        return None
    return raw.decode("utf-8", errors="replace")


def check(rc: int) -> None:
    """Raise the matching `WirelogError` subclass if `rc != WIRELOG_OK`.

    A value with no subclass raises the base `WirelogError` with ``code``
    set to the raw value. Its message is `error_string(rc)`, followed by
    wirelog's enumerator name in parentheses when `wirelog_error_name`
    returns one.

    Args:
        rc: The ``wirelog_error_t`` value a wirelog call returned.

    Raises:
        WirelogError: The subclass mapped to `rc`, or the base class.
    """
    code = int(rc)
    if code == int(ErrorCode.OK):
        return
    cls = _CODE_TO_CLS.get(code)
    if cls is not None:
        raise cls(error_string(code))
    message = error_string(code)
    name = _error_name(code)
    if name is not None:
        message = f"{message} ({name})"
    exc = WirelogError(message)
    exc.code = code
    raise exc


__all__ = [
    "WirelogError",
    "ParseError",
    "InvalidIRError",
    "TypedRowError",
    "ExecError",
    "WirelogMemoryError",
    "MemoryBudgetError",
    "WirelogIOError",
    "CompoundSaturatedError",
    "CompoundBusyError",
    "IterationLimitError",
    "WirelogVersionError",
    "WirelogModeError",
    "WirelogInternError",
    "SourceQueryError",
    "SourceQueryUnknownRelationError",
    "SourceQueryUnsupportedError",
    "SourceQueryBusyError",
    "SourceQueryWorkLimitError",
    "check",
    "error_string",
    "raise_for_source_status",
]
