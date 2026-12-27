# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""High-level batch pipeline: Program → optimize → evaluate → Result (#17 / #18).

`BatchProgram` is the simplest way to compute the full IDB closure of a
wirelog program from Python. It owns a `Program`, an executor, and the
optimizer step, and produces a `Result` from `evaluate()`.

Lifetime ordering is enforced by the wrapping classes: the executor and
every `Result` are freed before the program, also when the `Program` is
closed or garbage collected first. A result needs no executor, so it can
outlive its `BatchProgram`.

Result rows are extracted by writing the relation to a temporary CSV via
`wirelog_result_write_csv` and re-parsing it with the stdlib `csv`
module. The public wirelog ABI does not yet expose a row iterator on the
result handle, so this is the portable path; the implementation can be
swapped behind the same `Result.relation(name)` API when wirelog adds
one.
"""

from __future__ import annotations

import contextlib
import csv
import ctypes
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import TracebackType
from typing import Any

from ._core.errors import ExecError, check
from ._core.escapes import call_c
from ._core.stdcapture import capture_c_stdout
from ._ffi import LIB
from ._ffi import _executor as _executor_ffi  # noqa: F401  -- registers argtypes
from ._ffi._enums import ColumnType, CompoundKind
from ._ffi._owned import OwnedExecutor, OwnedResult
from ._ffi._parser import has_intern_reverse_api
from ._ffi._types import InternHandle, ResultHandle
from .io_adapter import capture_adapter_failure
from .program import Program, Schema, _read_schema, _symbol_text_from_program


def _raise_exec(rc_value: int) -> None:
    """Raise on a failing wirelog call whose out-`rc` may not be set."""
    if rc_value:
        check(rc_value)
    raise ExecError("wirelog call failed (no error code reported)")


def _convert_inline_slot(cell: str) -> int | float | str:
    """Convert one CSV cell from an `inline` compound column.

    wirelog's public schema does not expose per-slot types for an inline
    compound, so integers become `int`, decimal floats become `float`,
    and anything else stays `str`.
    """
    try:
        return int(cell)
    except ValueError:
        pass
    try:
        return float(cell)
    except ValueError:
        return cell


class BatchProgram(contextlib.AbstractContextManager["BatchProgram"]):
    """Owns a `Program` plus its executor and exposes the batch
    optimize → evaluate pipeline."""

    def __init__(self, program: Program) -> None:
        self._program = program
        self._executor = OwnedExecutor()
        self._closed = False

    @classmethod
    def from_string(cls, source: str) -> BatchProgram:
        return cls(Program.from_string(source))

    @classmethod
    def from_file(cls, path: str | Path) -> BatchProgram:
        # wirelog's `wirelog_parse_with_error_info` for paths is not yet
        # implemented; read the file ourselves so `BatchProgram.from_file`
        # works against the current library and transparently picks up
        # the C path once wirelog exposes it.
        text = Path(path).read_text(encoding="utf-8")
        return cls(Program.from_string(text))

    # --- pipeline -----------------------------------------------------------

    def optimize(self) -> None:
        """Run wirelog's optimizer over the owned program."""
        self._check_open()
        rc = ctypes.c_int(0)
        ok = LIB.wirelog_optimize(self._program._handle, ctypes.byref(rc))
        if not ok:
            _raise_exec(rc.value)

    def _ensure_executor(self) -> None:
        if self._executor.value:
            return
        if self._program._closed:
            raise ExecError("Program is closed")
        program = self._program._owned
        # An empty owner borrows the program during the call, so that another
        # thread that closes it does not free it under wirelog. It is local:
        # if a signal handler raises before the new executor borrows the
        # program, `close()` cannot end this borrow, and the frames of the
        # traceback free the executor before this one.
        guard = OwnedExecutor()
        if not program.lend(guard):
            raise ExecError("Program is closed")
        rc = ctypes.c_int(0)
        # Creating the executor loads every `.input` relation.
        with capture_adapter_failure() as failure:
            created = call_c(
                LIB.wirelog_executor_create,
                program,
                ctypes.byref(rc),
                undo=OwnedExecutor.free,
                stored=failure.take_error,
            )
        if not created:
            failure.raise_if_set()
            _raise_exec(rc.value)
        self._executor = created
        guard.free()  # frees nothing, and ends its borrow

    def load_facts_from_csv(self, relation: str, csv_path: str | Path) -> None:
        """Load EDB rows for `relation` from a CSV file (batch-only)."""
        self._check_open()
        self._ensure_executor()
        rc = ctypes.c_int(0)
        ok = LIB.wirelog_load_facts_from_csv(
            self._executor,
            relation.encode("utf-8"),
            str(csv_path).encode("utf-8"),
            ctypes.byref(rc),
        )
        if not ok:
            _raise_exec(rc.value)

    def evaluate(self) -> Result:
        """Run the executor and return a `Result` handle.

        Raises:
            WirelogIOError: an I/O adapter failed to load an `.input`
                relation; `__cause__` is its exception. Close this program
                and create a new one to try again.
        """
        self._check_open()
        self._ensure_executor()
        rc = ctypes.c_int(0)
        h = LIB.wirelog_evaluate(self._executor, ctypes.byref(rc))
        if not h:
            _raise_exec(rc.value)
        return Result(h, program=self._program)

    def load_all_facts(self) -> None:
        """Load every inline `.dl` fact into the executor.

        Maps to `wirelog_load_all_facts`. Call before `evaluate()` to
        seed the EDB from the program's inline facts.
        """
        self._check_open()
        self._ensure_executor()
        rc = LIB.wirelog_load_all_facts(
            self._program._handle,
            self._executor,
        )
        if rc != 0:
            check(rc)

    def load_input_files(self) -> None:
        """Process every `.input` directive in the program.

        Maps to `wirelog_load_input_files`. Resolves CSV paths relative
        to the working directory. Creating the executor already loads the
        same directives, so an I/O adapter may be read twice.

        Raises:
            WirelogIOError: an I/O adapter failed to load an `.input`
                relation; `__cause__` is its exception. Close this program
                and create a new one to try again.
        """
        self._check_open()
        self._ensure_executor()
        with capture_adapter_failure() as failure:
            rc = call_c(
                LIB.wirelog_load_input_files,
                self._program._handle,
                self._executor,
                stored=failure.take_error,
            )
        if rc != 0:
            failure.raise_if_set()
            check(rc)

    def optimizer_debug(self) -> str:
        """Return the `wirelog_optimizer_debug` output as a string.

        Captures the C-level stdout the function writes through a
        temporary fd-1 redirect.
        """
        self._check_open()
        with capture_c_stdout() as buf:
            LIB.wirelog_optimizer_debug(self._program._handle)
        return buf.getvalue().decode("utf-8", errors="replace")

    # --- lifecycle ----------------------------------------------------------

    @property
    def program(self) -> Program:
        return self._program

    def _check_open(self) -> None:
        if self._closed:
            raise ExecError("BatchProgram is closed")
        if self._program._closed:  # the executor points into the program
            raise ExecError("Program is closed")

    def close(self) -> None:
        self._closed = True  # first, so an interrupted close() refuses further calls
        self._executor.free()
        if self._program is not None:
            self._program.close()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class Result(contextlib.AbstractContextManager["Result"]):
    """Lazy view over a `wirelog_result_t`.

    Owns the handle, and borrows the parsed wirelog program for schema
    lookups: closing the `Program` or `BatchProgram` that produced the
    result frees the executor, but leaves the parsed program allocated
    until the result is closed or garbage collected.
    """

    def __init__(self, handle: ResultHandle, *, program: Program) -> None:
        if not handle.value:
            raise ExecError("null result handle")
        self._closed = False
        self._owned = OwnedResult.adopt(handle)
        self._program = program
        # Nothing is borrowed when the program was closed first, as by another
        # thread during `evaluate()`; `relation()` then raises.
        program._owned.lend(self._owned)

    @property
    def _handle(self) -> ResultHandle:
        self._check_open()
        return self._owned

    def cardinality(self, relation: str) -> int:
        """Return the number of tuples of `relation` in this result.

        It is 0 for a derived relation with no tuples, and also for a
        name the result has no entry for: an input relation that heads
        no rule, or a name the program does not declare. Unlike
        `relation`, it never raises for such a name, so a 0 does not tell
        the cases apart.

        Args:
            relation: Name of a relation.

        Returns:
            The tuple count.

        Raises:
            ExecError: If the result is closed.
        """
        self._check_open()
        return int(LIB.wirelog_result_relation_cardinality(self._handle, relation.encode("utf-8")))

    def write_csv(self, relation: str, path: str | Path) -> None:
        """Write every tuple of `relation` to a CSV file at `path`.

        wirelog writes the file itself: one row per tuple, no header, and
        an empty file for a derived relation with no tuples. A
        `FLOAT` column holds a number that `float()` reads back, and every
        other column an integer. A `STRING` (`symbol`) column therefore
        holds the symbol's intern id, not its text, so a file meant for
        another tool has ids such as ``0`` and ``1`` where the program had
        ``"x"`` and ``"y"``. Use `Result.symbol_text` or
        `Result.relation` to turn those ids back into text.

        Args:
            relation: Name of a derived (IDB) relation.
            path: Destination file; it is created or overwritten.

        Raises:
            ExecError: If the result is closed, or the result has no entry
                for `relation`: an input (EDB) relation that heads no
                rule, which is not part of the batch result, or a name the
                program does not declare.
            WirelogIOError: If `path` cannot be opened for writing.
        """
        self._check_open()
        rc = ctypes.c_int(0)
        ok = LIB.wirelog_result_write_csv(
            self._handle,
            relation.encode("utf-8"),
            str(path).encode("utf-8"),
            ctypes.byref(rc),
        )
        if not ok:
            _raise_exec(rc.value)

    def symbol_text(self, sym_id: int) -> str | None:
        """Return the text for an interned symbol id, or None if not found.

        Reads the borrowed program's intern table without interning
        anything. Works even after the `Program` or `BatchProgram` that
        produced this result is closed, because the result keeps the
        parsed program allocated until the result itself is closed.

        Args:
            sym_id: Signed 64-bit symbol id.

        Returns:
            The symbol text (including ``""`` if interned), or ``None`` if
            `sym_id` is unknown, negative, or out of range.

        Raises:
            TypeError: `sym_id` is a ``bool`` or not an integer.
            ValueError: `sym_id` is outside signed 64-bit integer range.
            WirelogVersionError: libwirelog is older than 0.74.0.
            ExecError: The result is closed, or the program was closed
                before this result could borrow it.
        """
        self._check_open()
        program = self._owned._needs
        if program is None or not program.value:
            raise ExecError("Program is closed")
        return _symbol_text_from_program(program, sym_id)

    def relation(self, name: str, *, decode_symbols: bool = True) -> list[tuple[Any, ...]]:
        """Materialise all tuples of `name` as Python tuples.

        Columns are converted using the program's declared schema:
        integer / unsigned-integer columns become `int`, `FLOAT` becomes
        `float` and `BOOL` becomes `bool`. A `STRING` (`symbol`) column
        is reverse-mapped through `wirelog_intern_reverse` and returned as
        its `str` text by default (`decode_symbols=True`). Pass
        `decode_symbols=False` to receive the raw intern ids as decimal
        `str` (for example ``'0'``), matching what `write_csv` writes.
        An `inline` compound column is returned as a nested `tuple` of
        its slot values (integers as `int`, decimals as `float`; symbol
        slots remain their integer ids because wirelog's schema does not
        expose per-slot types). For a rule head without a `.decl`,
        wirelog reports a schema with no columns, so every row is
        returned as a `tuple` of the raw CSV cells as `str` without type
        conversion or symbol decoding.
        A relation with no columns, such as `.decl p()`, returns `[()]`
        when it holds and `[]` when it is empty.

        The conversion also works after the `Program` or `BatchProgram`
        that produced this result is closed, for example by leaving its
        ``with`` block, because the result keeps wirelog's parsed program
        allocated until the result itself is closed.

        Args:
            name: Name of a derived (IDB) relation.
            decode_symbols: When True (the default), decode `STRING`
                columns from intern ids back into symbol text. Has no
                effect on undeclared rule heads, whose symbol columns
                are returned as intern ids because wirelog reports no
                column types.

        Returns:
            One tuple per row, or an empty list for a derived relation
            with no tuples.

        Raises:
            ExecError: If the result is closed, if the program was closed
                before this result could borrow it, if a row's width
                does not match the declared schema, or if the result has
                no entry for `name`: an input relation that heads no rule,
                or a name the program does not declare (see `write_csv`).
                `cardinality` returns 0 for these, as for an empty
                relation.
        """
        self._check_open()
        program = self._owned._needs  # the program this result borrows
        if program is None or not program.value:
            raise ExecError("Program is closed")
        schema = _read_schema(program, name)
        intern_handle: InternHandle | None = None
        if decode_symbols and has_intern_reverse_api():
            raw_intern = LIB.wirelog_program_get_intern(program)
            if raw_intern:
                intern_handle = raw_intern
        fd, tmp_path = tempfile.mkstemp(suffix=".csv", prefix="pyrewire_res_")
        os.close(fd)
        try:
            self.write_csv(name, tmp_path)
            return list(self._read_csv(tmp_path, schema, intern_handle))
        finally:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)

    def relation_iter(self, name: str, *, decode_symbols: bool = True) -> Iterator[tuple[Any, ...]]:
        """Yield the tuples of `name`, converted exactly as `relation` does.

        This materialises the whole relation first.

        Args:
            name: Name of a derived (IDB) relation.
            decode_symbols: When True (the default), decode `STRING`
                columns from intern ids back into symbol text, as
                `relation` does.

        Yields:
            One tuple per row; nothing for a derived relation with no
            tuples.

        Raises:
            ExecError: In the cases `relation` raises it, when iteration
                starts.
        """
        yield from self.relation(name, decode_symbols=decode_symbols)

    def _read_csv(
        self,
        path: str,
        schema: Schema | None,
        intern_handle: InternHandle | None = None,
    ) -> Iterator[tuple[Any, ...]]:
        expected_width = (
            sum(
                col.compound_arity if col.compound_kind == CompoundKind.INLINE else 1
                for col in schema.columns
            )
            if schema is not None
            else 0
        )
        # wirelog writes a row of a relation with no columns as a blank line
        # (wirelog.h, wirelog_result_write_csv), so a blank line is a row:
        # `()` for no columns, a width mismatch for a schema with columns.
        # A non-empty row with no columns comes from a rule head without a
        # `.decl`, whose schema wirelog reports with no columns: its raw
        # cells are returned as `str`.
        with open(path, newline="", encoding="utf-8") as fh:
            for raw in csv.reader(fh):
                if schema is None or not schema.columns:
                    yield tuple(raw)
                    continue
                if len(raw) != expected_width:
                    raise ExecError(
                        f"row width mismatch for relation {schema.relation!r}: "
                        f"got {len(raw)} cells, expected {expected_width}"
                    )
                converted: list[Any] = []
                pos = 0
                for col in schema.columns:
                    if col.compound_kind == CompoundKind.INLINE:
                        end = pos + col.compound_arity
                        slots = raw[pos:end]
                        pos = end
                        converted.append(tuple(_convert_inline_slot(c) for c in slots))
                        continue
                    cell = raw[pos]
                    pos += 1
                    if col.type in (
                        ColumnType.INT32,
                        ColumnType.INT64,
                        ColumnType.UINT32,
                        ColumnType.UINT64,
                    ):
                        converted.append(int(cell))
                    elif col.type == ColumnType.FLOAT:
                        converted.append(float(cell))
                    elif col.type == ColumnType.BOOL:
                        converted.append(cell.strip().lower() in ("1", "true", "t"))
                    elif col.type == ColumnType.STRING and intern_handle is not None:
                        try:
                            sid = int(cell)
                        except ValueError:
                            converted.append(cell)
                        else:
                            text = LIB.wirelog_intern_reverse(intern_handle, ctypes.c_int64(sid))
                            converted.append(text.decode("utf-8") if text is not None else cell)
                    else:
                        converted.append(cell)
                yield tuple(converted)

    # --- lifecycle ----------------------------------------------------------

    def _check_open(self) -> None:
        if self._closed:
            raise ExecError("Result is closed")

    def close(self) -> None:
        self._closed = True  # first, so an interrupted close() refuses further calls
        self._owned.free()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


__all__ = ["BatchProgram", "Result"]
