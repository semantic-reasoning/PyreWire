# Errors

Every fallible wirelog C entry point returns a `wirelog_error_t` integer code.
PyreWire maps any non-OK code to the matching typed Python exception, so
callers can write `except CompoundBusyError:` instead of inspecting raw
integers. An internal helper does the mapping. This page and the exception
docstrings call it `check()`, but it is not part of the public API. Import the
exception classes from `pyrewire`.

PyreWire adds three loader/session/intern-level errors —
[`WirelogVersionError`][pyrewire.WirelogVersionError],
[`WirelogModeError`][pyrewire.WirelogModeError], and
[`WirelogInternError`][pyrewire.WirelogInternError] —
that have no C counterpart and are never produced by `check()`.

## Error-code mapping

| `wirelog_error_t` | Code | Message text | Exception class |
|---|---|---|---|
| `WIRELOG_OK` | 0 | ok | — (`check()` returns `None`) |
| `WIRELOG_ERR_PARSE` | 1 | parse error | [`ParseError`][pyrewire.ParseError] |
| `WIRELOG_ERR_INVALID_IR` | 2 | invalid IR | [`InvalidIRError`][pyrewire.InvalidIRError] |
| `WIRELOG_ERR_EXEC` | 3 | execution error | [`ExecError`][pyrewire.ExecError] |
| `WIRELOG_ERR_MEMORY` | 4 | out of memory | [`WirelogMemoryError`][pyrewire.WirelogMemoryError] |
| `WIRELOG_ERR_IO` | 5 | I/O error | [`WirelogIOError`][pyrewire.WirelogIOError] |
| `WIRELOG_ERR_COMPOUND_SATURATED` | 6 | compound arena saturated | [`CompoundSaturatedError`][pyrewire.CompoundSaturatedError] |
| `WIRELOG_ERR_COMPOUND_BUSY` | 7 | compound arena busy | [`CompoundBusyError`][pyrewire.CompoundBusyError] |
| `WIRELOG_ERR_MEMORY_BUDGET` | 8 | memory budget exhausted | [`MemoryBudgetError`][pyrewire.MemoryBudgetError] (a `WirelogMemoryError`) |
| `WIRELOG_ERR_ITERATION_LIMIT` | 9 | iteration limit reached | [`IterationLimitError`][pyrewire.IterationLimitError] |
| `WIRELOG_ERR_UNKNOWN` and any other code | 255 or other | unknown error, or wirelog's own text for a newer code, followed by wirelog's name for the code in parentheses when it has one | [`WirelogError`][pyrewire.WirelogError] (base), with `code` set to the raw value |

Codes with no specific class (including `WIRELOG_ERR_UNKNOWN`/255) raise the
base [`WirelogError`][pyrewire.WirelogError] via `check()`'s
fallback. That exception's `code` is the raw `wirelog_error_t` value, so a
code added by a newer wirelog stays visible, for example as `code == 10`. When
`wirelog_error_name` names the code, the message ends with that name, for
example `unknown error (WIRELOG_ERR_UNKNOWN)` for 255. wirelog 0.74.0 names
only the codes in the table, so a code it does not define gets no name.

An exception raised through this mapping takes its message from wirelog's own
`wirelog_error_string` when the loaded library exports it, and from a built-in
table otherwise, so the wording depends on the loaded build. Match on the
exception class, not on the message.

[`ExecError`][pyrewire.ExecError] is not a catch-all for engine errors. To
catch every error wirelog reports, catch
[`WirelogError`][pyrewire.WirelogError].

### Memory budget and iteration limit

These two codes follow the retry guidance in wirelog's
[error model](https://github.com/semantic-reasoning/wirelog/blob/main/docs/ERROR_MODEL.md).
Neither is fixed by calling again unchanged. As wirelog's error model says,
check the operation's rollback and handle lifetime rules before retrying: a
failure code alone does not make repeating a call safe.

[`MemoryBudgetError`][pyrewire.MemoryBudgetError] (code 8) means wirelog's
managed-memory budget refused a request. wirelog 0.74.0 returns it from
evaluation, session creation, inserts and removes, `make_compound`, CSV fact
loading, and loading inline facts and `.input` files when a `BatchProgram`
creates its executor (on its first `evaluate()` or `load_*` call). A failure
raised by a Python I/O adapter still raises
[`WirelogIOError`][pyrewire.WirelogIOError].

- The budget applies to each wirelog session separately, not to the process.
  Every `EasySession` and `Session` has its own, and so does each
  `BatchProgram` (its executor holds one session). The `Result` objects a
  `BatchProgram` returns count against that program's budget until they are
  closed. Closing other sessions, other programs or their results gives the
  refused one nothing back.
- Retry only after closing earlier results of the same `BatchProgram`, with
  less demand from that session (less input, removed rows, a smaller
  program), in a fresh session with less data, or with a larger budget. More
  free system memory does not help.
- The budget is the `WIRELOG_MEMORY_BUDGET` environment variable, in decimal
  bytes, when it is set. Otherwise wirelog uses the smaller of the cgroup
  memory limit and `RLIMIT_AS`. wirelog can also read a Windows job memory
  limit, but only from a job handle passed in session options, which
  PyreWire does not pass, so on Windows only `WIRELOG_MEMORY_BUDGET` sets a
  budget. With no finite limit, no budget is enforced.
- A budget below 256 MiB, zero, or a value that is not a decimal number is
  invalid configuration, not a budget refusal, and raises
  [`ExecError`][pyrewire.ExecError] when the session is created. That
  includes an automatic limit below 256 MiB, such as a small cgroup or
  `ulimit -v`. An `EasySession` creates its wirelog session lazily, so the
  error appears on its first insert, step or snapshot unless it was opened
  with `eager_build=True`.
- It subclasses [`WirelogMemoryError`][pyrewire.WirelogMemoryError], so
  `except WirelogMemoryError` catches both an allocation failure (code 4) and
  a budget refusal. Check the type or `exc.code` to tell them apart. It is not
  an `ExecError` or a `WirelogIOError`, so handlers for those no longer catch
  the paths that wirelog moved to this code: inserts, removes and inline
  facts (which returned `WIRELOG_ERR_EXEC`), loading `.input` files when a
  `BatchProgram` creates its executor and a refused symbol in
  `load_facts_from_csv` (which returned `WIRELOG_ERR_IO`).
- Interning a string has no error code. When wirelog refuses to intern one,
  for example in `EasySession.insert`, PyreWire raises
  [`WirelogInternError`][pyrewire.WirelogInternError] instead.

[`IterationLimitError`][pyrewire.IterationLimitError] (code 9) means an
evaluation reached wirelog's fixed iteration limit before it converged.
`BatchProgram.evaluate`, `EasySession.snapshot` and `step`, and
`Session.snapshot` and `step` (and their typed and array forms) can raise it,
as can their async counterparts.

- A capped snapshot delivers no rows of any relation, and a capped step
  reports no delta.
- The inserted input stays pending. The same input reaches the same limit,
  so remove input or change the program before calling again.
- A capped step gives up the delta baseline. On a session that had already
  completed an evaluation, the next step that completes reports no delta,
  even if the model changed; later steps report from that model. State built
  from step deltas is then out of date: rebuild it in a fresh session.

### PyreWire-only errors (not produced by `check()`)

- [`WirelogVersionError`][pyrewire.WirelogVersionError] — raised
  when the loaded libwirelog is missing an optional capability or symbol
  required by a PyreWire API.
- [`WirelogModeError`][pyrewire.WirelogModeError] — raised by
  session classes when an operation is attempted in the wrong session mode
  (step/snapshot/query); the session must be closed and reopened to switch
  modes.
- [`WirelogInternError`][pyrewire.WirelogInternError] — raised
  when interning a string or a symbol-id reverse lookup fails.

### Typed-row errors (not produced by `check()`)

`Session.insert_typed` and `Session.remove_typed` raise
[`TypedRowError`][pyrewire.TypedRowError] when wirelog rejects a row and reports
why, for example a NaN in a `float` column or `2**40` in an `int32` column. It
subclasses
[`ExecError`][pyrewire.ExecError], so existing `except ExecError` handlers still
catch it. `row_index` and `column` locate the problem, or are `None` when wirelog
reported no position. `engine_message` is wirelog's own text, or `None`.
`typed_code` is an `int`; compare it with
[`TypedErrorCode`][pyrewire.TypedErrorCode], and do not read `exc.code`, which is
the inherited `ExecError` code.

| `TypedErrorCode` | Value | Meaning |
|---|---|---|
| `NONE` | 0 | no typed error reported; never raised as `TypedRowError` |
| `DESCRIPTOR` | 1 | the row descriptor is malformed |
| `SCHEMA` | 2 | the descriptor disagrees with the relation |
| `VALUE` | 3 | a value cannot be represented in its column |

PyreWire finds some problems before it calls wirelog, and those do not raise
`TypedRowError`. For example, a row of the wrong width raises `ValueError`, a
`str` value raises `TypeError`, and an undeclared relation raises plain
`ExecError`. The `Raises` section of `Session.insert_typed` has the full list.

An integer that does not fit in 64 bits is such a case: it raises `ValueError`,
not `TypedRowError`, even in an `int32` column. Every insert and remove call on
`EasySession` and `Session` checks this, and a refused call stores or removes
nothing. The narrower `int32` range is checked only by the typed calls. An
untyped call such as `EasySession.insert` stores `2**40` in an `int32` column
unchanged.

### Source-query statuses (not produced by `check()`)

The host source visit calls (`EasySession.source_visit`,
`Session.source_visit`, wirelog >= 0.73.0) and the inspection calls
(`source_count`, `source_key_exists`, `source_validate`, `lookup_symbol`,
wirelog >= 0.72.0) return a
`wirelog_source_query_status_t`, mirrored by
[`SourceQueryStatus`][pyrewire.SourceQueryStatus]. Its numbers
overlap `wirelog_error_t` (4 is `BUSY` here but `MEMORY` there), so PyreWire
maps it separately and every non-OK status raises a
[`SourceQueryError`][pyrewire.SourceQueryError]. A failure is
never reported as an empty result. Read `exc.status`, not `exc.code`.

| `SourceQueryStatus` | Value | Exception class |
|---|---|---|
| `OK` | 0 | — (no exception) |
| `INVALID_ARGUMENT` | 1 | [`SourceQueryError`][pyrewire.SourceQueryError] (base) |
| `UNKNOWN_RELATION` | 2 | [`SourceQueryUnknownRelationError`][pyrewire.SourceQueryUnknownRelationError] |
| `UNSUPPORTED` | 3 | [`SourceQueryUnsupportedError`][pyrewire.SourceQueryUnsupportedError] |
| `BUSY` | 4 | [`SourceQueryBusyError`][pyrewire.SourceQueryBusyError] |
| `WORK_LIMIT` | 5 | [`SourceQueryWorkLimitError`][pyrewire.SourceQueryWorkLimitError] |
| `OVERFLOW`, `MEMORY`, `INITIALIZATION_FAILED`, `INTERNAL_ERROR` | 6–9 | [`SourceQueryError`][pyrewire.SourceQueryError] (base) |

## Exception handling

```python
from pyrewire import ParseError, Program
from pyrewire import CompoundBusyError  # see docs/semantics/compounds.md for retry loop

try:
    prog = Program.from_file("rules.wl")
except ParseError as exc:
    # line and column are populated for file-based parsing
    loc = f"{exc.source}:{exc.line}:{exc.column}" if exc.line else str(exc.source)
    print(f"Parse failed at {loc}: {exc}")
```

[`CompoundBusyError`][pyrewire.CompoundBusyError] is a transient arena-contention error that should be retried with backoff — see the [retry loop in the Compounds semantics guide](../semantics/compounds.md#retry-loop-for-compoundbusyerror).

## Exception classes

::: pyrewire.WirelogError

::: pyrewire.ParseError

::: pyrewire.InvalidIRError

::: pyrewire.ExecError

::: pyrewire.TypedRowError

::: pyrewire.WirelogMemoryError

::: pyrewire.MemoryBudgetError

::: pyrewire.WirelogIOError

::: pyrewire.CompoundSaturatedError

::: pyrewire.CompoundBusyError

::: pyrewire.IterationLimitError

::: pyrewire.WirelogVersionError

::: pyrewire.WirelogModeError

::: pyrewire.WirelogInternError

::: pyrewire.SourceQueryError

::: pyrewire.SourceQueryUnknownRelationError

::: pyrewire.SourceQueryUnsupportedError

::: pyrewire.SourceQueryBusyError

::: pyrewire.SourceQueryWorkLimitError

::: pyrewire.SourceQueryStatus

::: pyrewire.TypedErrorCode
