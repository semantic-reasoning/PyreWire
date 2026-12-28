# Changelog

All notable changes to PyreWire are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). PyreWire and
wirelog version independently; each PyreWire release declares a runtime
wirelog floor and a validated wirelog ref (see
[versioning rule](docs/versioning.md)).

## [Unreleased]

### Changed
- `examples/05_crc32_checksum.py` and `examples/14_arithmetic_operations.py`
  return `Result.relation()` rows unchanged. Each used to rebuild its
  `symbol` columns from a table keyed on a numeric column of the same row,
  a workaround for intern ids that has been unnecessary since 1.2.0
  decodes symbols by default (#257). The output is the same.

### Fixed
- `docs/quickstart.md` now says that the NumPy zero-copy example needs
  `pip install "pyrewire[numpy]"`; on a base install its first line raised
  `ModuleNotFoundError`.

## [1.2.0] - 2026-12-27

### Added
- `ErrorCode.MEMORY_BUDGET` (8) and `ErrorCode.ITERATION_LIMIT` (9)
  mirror `WIRELOG_ERR_MEMORY_BUDGET` and `WIRELOG_ERR_ITERATION_LIMIT`,
  and `error_string()` has fallback text for both. (#256)
- `MemoryBudgetError` and `IterationLimitError`. A refusal by wirelog's
  managed-memory budget (`WIRELOG_ERR_MEMORY_BUDGET`) raises
  `MemoryBudgetError`, a subclass of `WirelogMemoryError`. An evaluation
  that reaches wirelog's fixed iteration limit
  (`WIRELOG_ERR_ITERATION_LIMIT`) raises `IterationLimitError`. The Errors
  reference says when each can be retried. (#256)
- `Program.symbol_text(id)`, `Result.symbol_text(id)`,
  `EasySession.symbol_text(id)`, `Session.symbol_text(id)`, and their
  async counterparts `AsyncEasySession.symbol_text(id)` /
  `AsyncSession.symbol_text(id)` wrap wirelog 0.74.0's reverse symbol
  lookup (`wirelog_intern_reverse`, `wirelog_easy_symbol_text`, and
  `wirelog_session_symbol_text`). They map an interned symbol id back to
  an owned Python `str` without interning or triggering evaluation,
  return `None` for unknown or negative ids (distinct from an interned
  empty string `""`), and are safe to call from inside delta, snapshot,
  and `source_visit` callbacks. (#257)
- `EasySession.source_visit` / `Session.source_visit` and their
  `source_rows` counterparts wrap wirelog's host source visit
  (`wirelog_easy_source_visit` / `wirelog_session_source_visit`). They
  pass the rows the host inserted into a relation and has not removed,
  never rows derived by rules, to a Python callback without evaluating;
  `max_rows` is required, and returning `False` from the callback stops
  the visit. New public names: `SourceVisitResult`, `SourceQueryStatus`,
  and the `SourceQueryError` hierarchy (`SourceQueryUnknownRelationError`,
  `SourceQueryUnsupportedError`, `SourceQueryBusyError`,
  `SourceQueryWorkLimitError`). Mutating, evaluating or closing a session
  from inside its own visit callback raises `SourceQueryBusyError` before
  reaching the C library, where closing would abort the process. See
  `examples/source_visit.py` and the Source visit semantics page. (#205)
- The visit first shipped in wirelog 0.73.0. The minimum runtime version
  is now 0.74.0; importing PyreWire with an older libwirelog raises
  `WirelogVersionError`. See Changed below.
- `source_count`, `source_key_exists`, `source_validate` and
  `lookup_symbol` on `EasySession` and `Session` wrap the rest of
  wirelog's host source inspection (`wirelog_easy_source_count`,
  `wirelog_session_source_count` and their siblings). They count host
  source occurrences of a row, test first-column key presence, validate a
  relation without reading rows, and look a symbol up without interning
  it; inspecting never grows the intern table. `AsyncEasySession` and
  `AsyncSession` gain these four plus `source_rows`. See
  `examples/source_inspection.py` and the Source inspection semantics
  page. These calls need wirelog 0.72.0 or newer. A symbol lookup that fails
  while `source_count` or `source_key_exists` encodes a row is reported
  under that call's name, relation and `max_rows`, and the message names
  the symbol. So is a failed relation check when the row holds a symbol
  the session never interned. (#208, #215)
- `AsyncEasySession.source_visit` and `AsyncSession.source_visit` mirror
  the callback visit. The callback is a plain function that runs on the
  proxy's worker thread, not on the event loop. Calling the same proxy
  from inside the callback, for example through
  `asyncio.run_coroutine_threadsafe(...).result()`, raises
  `SourceQueryBusyError` instead of deadlocking; calls from other tasks
  queue behind the visit. Cancelling the awaiting task stops the visit
  before its next row. (#217)
- A declared zero-width relation (`.decl z()`) is outside the inspected
  subset: `EasySession` and `Session` both raise
  `SourceQueryUnsupportedError` for it from `source_visit`,
  `source_rows`, `source_validate`, `source_key_exists`, and
  `source_count` with a non-empty row. An empty `source_count` row
  raises `ValueError` before reaching wirelog. (#209)
- `SourceQueryError` and its subclasses can be pickled and copied, so
  an error raised in a `multiprocessing` or `ProcessPoolExecutor` worker
  reaches the parent with its `status`, `relation`, `visited` and
  `max_rows`. (#209)

### Changed
- `Result.relation()` and `Result.relation_iter()` now decode `STRING`
  (`symbol`) columns back into text by default (`decode_symbols=True`)
  using `wirelog_intern_reverse`; pass `decode_symbols=False` to
  receive the raw intern ids as decimal strings. `EasySession.step()`,
  `EasySession.snapshot()`, `EasySession.source_visit()`,
  `Session.source_visit()`, and `preview_inline_facts()` also fall back
  to wirelog's reverse lookup for symbols that appear only in the
  program text or rules. (#257)
- The interrupt tests that stop a free at every bytecode now run each in
  its own Python process (the `own_process` marker in
  `tests/conftest.py`). They leak a session or an executor by design each
  time the signal lands in its owner; together they left about 30 GB
  reserved in the pytest process, which Windows commits, and brought the
  Windows runners close to their commit limit. The pytest process now keeps
  about 0.5 GB of that, and on Linux `tests/test_interrupts.py` fails if it
  leaves more than 1 GB. (#250)
- The wheel build and release workflows build and install-test macOS
  wheels on the `xcode-27` runner (Apple Silicon, macOS 27 with Xcode 27)
  instead of `macos-15`. `MACOSX_DEPLOYMENT_TARGET` is now pinned to 11.0
  in the cibuildwheel macOS environment, so the wheels and the bundled
  libwirelog still support macOS 11.0 and newer, as the 1.1.4 wheels do.
- PR CI now tests macOS on the `xcode-27` runner (Apple Silicon,
  macOS 27 with Xcode 27) instead of `macos-latest`, whose jobs often
  waited for a runner until they were cancelled.
- The wheel build and release workflows build and install-test Windows
  wheels on the `windows-2025` runner instead of `windows-2025-vs2026`.
  Both name the same Windows Server 2025 image with Visual Studio 2026,
  and GitHub is deprecating the `-vs2026` label.
- PR CI now tests macOS on the `macos-latest` runner (Apple Silicon,
  currently macOS 26) instead of `macos-15`, whose jobs were often
  cancelled before any runner picked them up. Wheels are still built and
  install-tested on `macos-15`.
- PR CI now tests Windows on `windows-latest` instead of
  `windows-2025-vs2026`. Both currently name the same Windows Server
  2025 image with Visual Studio 2026, and GitHub is deprecating the
  `-vs2026` label.
- PR CI now runs its lint job and Linux tests on `ubuntu-26.04` instead
  of `ubuntu-24.04`. Linux wheels are still built on `ubuntu-24.04` in
  the `manylinux_2_28` container.
- The current development pin for bundled and validated wirelog builds
  moves from `v0.72.0` to `v0.74.0` at peeled SHA
  `2baaa42ac0fbfb815682b3fb607aee1624d2978c`.
- The minimum compatible runtime wirelog version is raised from
  `0.52.0` to `0.74.0`. The loader now rejects any older libwirelog at
  import time with `WirelogVersionError`, so source installs must provide
  a system `libwirelog` of `0.74.0` or newer. Wheels are unaffected
  because they bundle the validated build. 0.74.0 is needed for wirelog's
  I/O adapter ABI 3: its adapter registry accepts only its own ABI
  version, so no PyreWire build can register adapters with both 0.73.0
  and 0.74.0.
- Python I/O adapters register with wirelog's I/O adapter ABI 3.
  `IOContext.intern_string()` returns the symbol id to store in a
  `symbol` cell, where with wirelog 0.73.0 it returned the id plus one.
  An adapter that subtracted one from it must stop.
- With wirelog 0.74.0, a refusal by the managed-memory budget raises
  `MemoryBudgetError` in places that raised `WirelogMemoryError`,
  `ExecError` or `WirelogIOError` before: evaluation, session creation,
  inserts and removes, `make_compound`, CSV fact loading, and loading
  inline facts and `.input` files when a `BatchProgram` creates its
  executor. `except WirelogMemoryError` still catches it. Handlers for
  `ExecError` on those calls, and for `WirelogIOError` on `.input` file
  loading and `load_facts_from_csv`, no longer do. A failure raised by a
  Python I/O adapter still raises `WirelogIOError`. With 1.1.4 and
  wirelog 0.72.0, the refusals that wirelog already reported this way
  raised the base `WirelogError`. (#256)
- A recursive evaluation that reaches wirelog's fixed iteration limit
  raises `IterationLimitError` and delivers no rows. With wirelog 0.72.0
  it returned a partial result without an error. A capped step also gives
  up the delta baseline, so the next step that completes on a session
  that had evaluated before reports no delta. (#256)
- Update wheel and release workflows to `pypa/cibuildwheel@v4.4.0`.
- The methods of a closed `Program` raise `ExecError`. Before, most returned
  an empty value such as `None` or `0`, which was wrong. A `BatchProgram`
  whose `Program` was closed separately also raises `ExecError`. Before,
  `evaluate()` raised `InvalidIRError`, or crashed the process if the
  executor had already been created. On a closed
  `EasySession`, interning a new string, also through `insert` or `remove`,
  raises `ExecError` instead of `WirelogInternError`. (#232)
- On a `Session` whose `Program` was closed, `insert`, `remove`,
  `insert_batch`, `remove_batch` and `preview_inline_facts` raise
  `ExecError`. Before, the insert and remove calls accepted the rows, and
  `preview_inline_facts` returned `[]`. (#237)
- A `WirelogError` that `check()` raises for a `wirelog_error_t` value
  PyreWire does not map now has `code` set to the raw value instead of
  `ErrorCode.UNKNOWN` (255). Its message ends with wirelog's name for the
  code in parentheses when `wirelog_error_name` returns one, so code 255
  now reads `unknown error (WIRELOG_ERR_UNKNOWN)`. (#265)

### Fixed
- `Result.relation()` and `Result.relation_iter()` now return raw CSV
  cell strings (symbol columns are returned as intern ids, since wirelog
  reports no column types) instead of empty tuples `()` for a rule head
  without a `.decl` (where wirelog reports a schema with zero columns),
  and return `[]` when the undeclared head is empty. Zero-arity
  (nullary) relations with a tuple now return `[()]` instead of `[]`
  for both declared and undeclared heads. (#259, #274)
- `Result.relation()` and `Result.relation_iter()` now align columns
  correctly after an `inline` compound column (returning each inline
  compound as a nested tuple of its slot values) and raise `ExecError`
  when a CSV row's width does not match the declared schema instead of
  silently dropping trailing cells. (#258)
- `IOContext.intern_string()` now raises `WirelogInternError` when
  wirelog returns a negative result (`-1`) instead of returning `-1` to
  the adapter as a symbol id. Inside `read()`, the existing wrapper turns
  that into `WirelogIOError` with the `WirelogInternError` as
  `__cause__`. (#260)
- `error_string()` and `check()` no longer pass integers outside the
  signed 32-bit C `int` range to `wirelog_error_string`, preventing
  ctypes `c_int` wraparound from describing an out-of-range code as a
  different wirelog error. (#269)
- `Result.relation()` and `relation_iter()` return no rows, and
  `write_csv()` writes an empty file, for a derived relation with no
  tuples. Before, all three raised `ExecError`, the same error as for a
  misspelled name. They still raise `ExecError` for a name the result has
  no entry for: an input relation that heads no rule, or a name the
  program does not declare. `cardinality()` returns 0 for those as well as
  for an empty relation. The fix is in wirelog 0.74.0 (wirelog#2514).
  (#227)
- `Result.relation` and `Result.relation_iter` convert columns to `int`,
  `float` and `bool` also after the `Program` or `BatchProgram` that
  produced the result is closed, whether by `close()`, by leaving its
  `with` block, or by garbage collection of a temporary such as
  `BatchProgram.from_string(src).evaluate()`. Before, they silently
  returned every column as `str`. A result now keeps wirelog's parsed
  program (not the executor) allocated until the result is closed. (#245)
- Two threads closing the same `BatchProgram`, or the same
  `Session(lock=False)`, at once no longer let wirelog free the program
  while the first thread is still destroying the executor or session. The
  second `close()` now waits until the first has freed it. Other steps of
  `close()` still need the caller's own locking with `lock=False`. (#242)
- wirelog's program is freed after every `Session` and `BatchProgram`
  executor that uses it, as wirelog requires. Before, a `Session` or
  `BatchProgram` that was garbage collected without `close()` could free the
  program first: in a reference cycle, or on Python 3.11 to 3.13 when Ctrl-C
  arrived as it was collected. Closing a `Program` while a session or
  executor still uses it now frees wirelog's program when the last of them
  is closed; their calls raise `ExecError` until then. Closing the program
  from another thread during a session call, or inside a `source_visit`
  callback, no longer frees memory that the call uses. (#238)
- Ctrl-C, or any other exception raised by a signal handler, no longer leaves
  the internal lock of an `EasySession` or `Session` held. Before, every other
  thread that used the session then waited forever. This happened on Python
  3.14 (seen up to 3.14.10), because of a bug in CPython
  (python/cpython#148874). (#235)
- `Session` methods called after its `Program` was closed raise
  `ExecError: Program is closed`. Before, they passed the freed program to
  wirelog, which crashed the process in `source_count`, `source_key_exists`,
  `step` or `snapshot`, or returned wrong results, such as `None` from
  `lookup_symbol`. `close()` still works. (#237)
- Ctrl-C during `register_adapter` no longer leaves wirelog with a pointer to
  a freed adapter, which crashed the next program that used the scheme. After
  an interrupted `register_adapter` or `unregister_adapter`,
  `registered_schemes()` shows whether the adapter is registered, and it can
  be unregistered and registered again. (#234)
- Ctrl-C while PyreWire creates a program, session, executor or result no
  longer leaks it. Before, an interrupted `BatchProgram.evaluate()` kept the
  whole result in memory. (#234)
- Ctrl-C, or any other exception raised by a signal handler, during `close()`
  no longer makes PyreWire free the same wirelog object twice, which crashed
  the process. Call `close()` again to finish the cleanup. Until then, the
  object behaves as closed. This applies to `Program`, `EasySession`,
  `Session`, `BatchProgram` and `Result`. (#232)
- `aclose()` on the async proxies (`AsyncEasySession`, `AsyncSession`,
  `AsyncBatchProgram`) waits for the worker thread without blocking the
  event loop. A job still running on the worker that needs the loop to
  finish no longer deadlocks with it. (#217)
- `TypedRowError` can be pickled and copied. Before, `pickle.loads` and
  `copy.copy` raised `TypeError` because the constructor's
  `typed_code` argument is keyword-only, so the error could not be sent
  back from a worker process. Every PyreWire exception now keeps its
  type, arguments and attributes when pickled. (#209)
- Insert and remove calls on `EasySession` and `Session` raise
  `ValueError` for an integer that does not fit in a signed 64-bit lane,
  and store or remove nothing. Before, they kept the low 64 bits without
  an error, so `2**64 + 7` was stored as `7`, and removing it removed the
  row `7`. `insert_batch` and `remove_batch` also refuse NaN, infinite
  and out-of-range values in float and complex arrays, which were stored
  as another number, in most cases `-2**63`. To store an unsigned 64-bit value such
  as a hash in an `int64` column, convert it first:
  `h - 2**64 if h >= 2**63 else h`, or `arr.astype(np.int64)` for a
  `uint64` array.
  Some exception types change. `insert_typed` and `remove_typed` raise
  `ValueError` instead of `TypedRowError` for such an integer in an
  `int32` column, so `except ExecError` no longer catches it. They also
  raise `ValueError` instead of `OverflowError` for a number such as
  `Fraction(10**400)` in an integer column. Object and string arrays and
  infinities in a list raise `ValueError` instead of `OverflowError`.
  (#223)
- `make_compound` on `EasySession` and `Session` raises `ValueError`, and
  creates no compound, for a `CompoundArg` value that does not fit in the
  64-bit lane of its type: `-2**63 .. 2**63 - 1` for signed and STRING
  arguments, `0 .. 2**64 - 1` for UINT32 and UINT64. Before, the value
  was cut to its low 64 bits without an error, so `2**64 + 7` made the
  compound `f(7)`. A float that does not name an exact integer, such as
  `2.9`, raises `ValueError` instead of being truncated to `2`. A FLOAT
  argument raises `ValueError` instead of wirelog's bare `ExecError`, and
  an unknown column type raises `ValueError`. The width of INT32, UINT32
  and BOOL is still not checked, by PyreWire or by wirelog.
  Some values that worked before are refused. `-1` for a UINT32 or UINT64
  argument raises `ValueError`; pass `2**64 - 1` for all ones. A `str` or
  `bytes` value such as `"5"`, and an object with only `__int__`, raise
  `TypeError`. See the Compounds semantics page. (#226)
- An I/O adapter whose `read()` returns a row or cell that cannot be
  loaded makes the load fail with `WirelogIOError`. Before, the load
  succeeded with an empty relation, so the valid rows were lost too, and
  an integer that does not fit in 64 bits was cut to its low 64 bits. A
  refused read also no longer leaks its buffer. `read()` may now return a
  NumPy array or a generator; both loaded as an empty relation in most
  cases. (#225)
- When an I/O adapter's `read()` or `validate()` fails, `WirelogIOError`
  names the adapter, the relation and the reason, and its `__cause__` is
  the adapter's exception. Before, the message was only `I/O error`, and
  a failure on the second read of `load_input_files()` raised the base
  `WirelogError`. `KeyboardInterrupt` and `SystemExit` raised in an
  adapter now pass through unchanged instead of becoming
  `WirelogIOError`. (#225)
- An `IOContext` raises `RuntimeError` when it is used after the callback
  that received it, because wirelog may have freed the context. An
  adapter that stored the `ctx` of `validate()` for use in `read()` must
  use the `ctx` that `read()` receives. (#225)
- An interrupt, such as Ctrl-C, can no longer leave an internal PyreWire
  lock held when an evaluation starts, when an adapter load allocates its
  first buffer or when symbols are decoded. On CPython 3.14 the process
  could then hang on a later call. (#230)
- Ctrl-C, or any other exception raised by a signal handler, is no longer
  lost when it arrives while wirelog is running on the main thread. Before,
  `step()`, `snapshot()`, `source_visit()`, `source_rows()` and their
  variants could return with rows missing, and an I/O adapter load could
  give an empty relation or a bare `I/O error`. The exception is now raised
  when the call returns, and a request to stop is raised before any other
  exception. During such a call PyreWire replaces `sys.unraisablehook`, so
  unrelated reports reach your own hook when the call ends. See Signals and
  Ctrl-C on the Threading page for the state after an interrupt. (#230)
- Delta events of a `step()` that fails are dropped. Before, the next
  `step()` returned them as its own. (#230)
- An interrupt while a session registers its delta callback no longer makes
  every later `step()` return no events. An exception that a signal handler
  raises while `EasySession` decodes a symbol is raised instead of leaving
  the raw id in the row. (#230)
- Ctrl-C is no longer lost when it arrives while PyreWire prepares the
  error for a failed I/O adapter. (#230)
- A `SystemExit` raised by the `__str__` method of an adapter's exception
  is raised as it is, like any other `sys.exit()` in an adapter. (#230)

## [1.1.4] - 2026-11-25

### Changed
- The pin for bundled and validated wirelog builds
  moves from `v0.70.0` to `v0.72.0` at peeled SHA
  `a782f54cdc13fa36dafb98ec4c80901cf240d3fe`.
- The minimum compatible runtime wirelog version remains `0.52.0`.
  This is a bundled-engine refresh; the PyreWire public API is unchanged.
- Update wheel and release workflows to `pypa/cibuildwheel@v4.3.5`.

## [1.1.3] - 2026-10-25

### Added
- CPython 3.15 wheels for Linux, macOS, and Windows, with CI and wheel
  installation coverage and required artifact checks before publishing.

### Changed
- Update release actions to `actions/upload-artifact@v7.0.2`,
  `actions/download-artifact@v8.0.2`, and `pypa/cibuildwheel@v4.3.1`.
- Bundled wirelog remains `v0.70.0` at peeled SHA
  `c353350232c35356b34085abf5780a2fcb81e80f`; the minimum compatible
  runtime remains `0.52.0`.

### Fixed
- Accept Python 3.15's updated `__index__` protocol error wording in
  typed-row regression tests.

## [1.1.2] - 2026-09-22

### Changed
- The pin for bundled and validated wirelog builds
  moves from `v0.62.0` to `v0.70.0` at peeled SHA
  `c353350232c35356b34085abf5780a2fcb81e80f`.
- The minimum compatible runtime wirelog version remains `0.52.0`.
  This is a bundled-engine refresh; the PyreWire public API is unchanged.

## [1.1.1] - 2026-09-12

### Added
- Typed rows on `Session`: `insert_typed`, `remove_typed`,
  `snapshot_typed`, `step_typed`, and `set_typed_delta_callback`
  preserve FLOAT values across the Python/C boundary. `TypedRowError`
  and `TypedErrorCode` expose engine validation diagnostics.
  These methods require wirelog >= `0.60.0`; on older supported engines
  (including `0.52.0`) they raise `WirelogVersionError` while the
  existing APIs remain available.

### Changed
- The pin for bundled and validated wirelog builds
  moves from `v0.60.0` to `v0.62.0` at peeled SHA
  `39a57cf3c4cdf02f97df0e951fe8ecea7a831e2c`.
- The minimum compatible runtime wirelog version remains `0.52.0`.
  wirelog 0.62.0 adds `wirelog_program_get_plan_error` relative to
  0.60.0, and the library SONAME is unchanged, so no PyreWire code
  stops supporting `0.52.0`.
- **Arithmetic precedence changes with wirelog `0.61.0` and newer**:
  `A + B * C` now means `A + (B * C)`, so `2 + 3 * 4` produces
  `14` instead of `22`. The bundled `0.62.0` engine includes this change;
  existing programs may produce different results. Add explicit
  parentheses to preserve an intended evaluation order.

## [1.0.6] - 2026-09-05

### Changed
- The bundled and validated wirelog ref moves from `v0.54.0` to
  `v0.60.0` at peeled SHA
  `300f3e5150095c85331b561f1f42d99c27b4746f`.
- The minimum compatible runtime wirelog version remains `0.52.0`.
  wirelog 0.60.0 adds 19 exported symbols and removes none, and the
  library SONAME is unchanged, so no PyreWire code stops supporting
  `0.52.0`. The PyreWire public API is unchanged; none of the new
  symbols is wrapped yet.
- **A recursive `min()`/`max()` aggregate that shares an SCC with any
  other relation is now refused** (wirelog#1021). This is an
  engine-level compatibility break that reaches every PyreWire entry
  point: `optimize()` still succeeds, and `evaluate()` raises
  `InvalidIRError`. Programs that ran on 0.54.0 can stop running here.

  The refusal is deliberate. Such a consumer reads the aggregate's
  *per-iteration* content -- each round's per-rule output, before that
  round's cross-rule domination -- so what it observes is decided by the
  engine's evaluation strategy rather than by the program. The shape

      Label(x, min(x)) :- Edge(x, y).
      Label(y, min(y)) :- Edge(x, y).
      Label(x, min(l)) :- Label(y, l), Edge(y, x).
      Big(x)           :- Label(x, l), l > 2.
      Label(x, min(9)) :- Big(x).

  over `Edge(1,2) (2,3) (3,4)` returned `Label` all-1 on 0.54.0 while
  still reporting `Big(3)` and `Big(4)` -- two nodes said to carry a
  label above 2 when no surviving label exceeds 1.

  The rule is coarse, and upstream says so: programs that answer
  correctly today are refused too. The workaround is to break the
  feedback edge so the consumer lands in a later stratum -- dropping
  `Label(x, min(9)) :- Big(x).` above yields `Label` all-1 with an empty
  `Big`. Narrowing the rule is tracked as wirelog#1135.

  wirelog's own rejection is silent at the default log level, and
  `wl_plan_from_program()` has no error channel (wirelog#1137), so
  PyreWire can only surface the generic `InvalidIRError`; it has no
  message naming the relations involved. Set `WL_LOG=EVAL:1` in the
  environment to get the engine's diagnostic on stderr.
- **Positive `side` compound patterns now work in any body-atom
  position** (wirelog#994). Their generated side-relation joins are
  spliced onto the left-deep body chain, so conjunction order no longer
  changes the result. A program that compensated for the old
  order-dependence may need its body order revisited.

### Added
- **Float columns, float literals and the `average()` aggregate now
  work**, delivered by the engine bump. A `.decl` may declare a `float`
  column, a fact may carry a float literal, and `average()` over a
  `float` operand returns a float. PyreWire needed no change to carry
  them: a `float` column decodes as a Python `float` through the
  existing result path. `-0.0` and `+0.0` canonicalize to the same
  `+0.0` value on ingress, so they collapse to one row.

  Float values reach a program through its **source text** only.
  `EasySession.insert()` still carries `int64` lanes and raises
  `ExecError` on a Python `float`; wirelog 0.60.0 adds
  `wirelog_session_insert_typed()` for typed ingress, and PyreWire does
  not wrap it yet.
- **Arithmetic expressions in a rule head** (`A + B`, `A - B`, `A * B`,
  `A / B`, `A % B`) and multi-line `.decl` continuations, also from the
  bump. Arithmetic parses left-associatively: `A + B * C` means
  `(A + B) * C`, not the conventional multiplication-first grouping.
  Division truncates toward zero and the remainder keeps the dividend's
  sign.
- `examples/14_arithmetic_operations.py`, a port of wirelog
  `examples/14-arithmetic-operations`, covering both of the above
  against wirelog's own golden output. It is skipped on engines older
  than 0.60.0, where the whole program is a parse error.
- wirelog 0.60.0 exposes `wirelog_program_relation_has_input()`, which
  reports whether a relation carries a parsed `.input` directive without
  opening its source (wirelog#1070). PyreWire does not wrap it yet.

### Fixed
- Engine fixes picked up by the bump, none of them reachable through
  PyreWire's surface: a partial NULL guard in the columnar evaluator's
  post-eval skip (wirelog#1075, unreachable without editing library
  code), out-of-range dependency-graph edges corrupting SCC detection
  (wirelog#1083, reachable only by an embedder building the graph by
  hand), and arrangement row counts overflowing their hash-table sizes
  (wirelog#1074, needs more than 2^30 rows in one arrangement).

## [1.0.5] - 2026-08-11

### Fixed
- `BatchProgram.optimize()` no longer corrupts head bindings for a rule
  with four or more body atoms (#180). The engine's SIP-inserted semijoin
  widened the reported output layout by the right relation's arity, which
  shifted every column resolved above it; the out-of-range lookup fell
  back to column 0, so the last head variable came back as `0` while the
  row count and arity stayed correct. Fixed upstream in wirelog#955 and
  delivered here by the engine bump below. There was nothing to fix in
  PyreWire — `optimize()` is a faithful passthrough — so a source install
  resolving an older system `libwirelog` is still affected.
- `crc32_ethernet()` now agrees with externally computed CRCs. Through
  wirelog 0.53.0 it returned a checksum that matched no stored value, so
  `examples/05_crc32_checksum` classified every frame as corrupt.

### Changed
- The bundled and validated wirelog ref moves from `v0.53.0` to
  `v0.54.0` at peeled SHA
  `9f80877c82564cb92ea45bd6fffc2d681b0e13de`.
- The minimum compatible runtime wirelog version remains `0.52.0`.
  wirelog 0.54.0's public C header change is additive — one appended
  `wirelog_str_fn_t` member and documentation — and the library SONAME is
  unchanged, so no PyreWire code stops supporting `0.52.0`. The PyreWire
  public API is unchanged. Tests covering behavior that only wirelog
  `0.54.0` provides are skipped on older runtimes.
- `EasySession.insert()` now raises when the row is wider or narrower
  than the relation's `.decl`, on the first insert as well as later ones
  (wirelog#1038). Previously a relation's width was whatever its first
  producer supplied: too narrow fabricated a zero column, too wide
  dropped the surplus, both silently.
- Programs that are heavy on joins may evaluate more slowly. wirelog#955
  removes an under-derivation that the previous speed depended on, so
  correct answers cost more than the wrong ones did — upstream measured
  DOOP W=1 at ~94 s before and ~1,414 s after.
- `wirelog_program_get_facts`, `wirelog_io_ctx_num_cols`, and
  `wirelog_io_ctx_col_type` report the *physical* row stride rather than
  the declared column count. The two differ only for a relation declaring
  an `inline` compound column. PyreWire passes all three through
  unchanged, so its own contract is unaffected; an embedder that
  reconstructed the stride from a schema of its own should read wirelog's
  release notes.

## [1.0.4] - 2026-07-31

### Changed
- The bundled and validated wirelog ref moves from `v0.52.0` to
  `v0.53.0` at peeled SHA
  `668f82ad69c2bbfc8e8111839302adf1360f55da`.
- The minimum compatible runtime wirelog version remains `0.52.0`;
  wirelog 0.53.0 does not change the public C headers or library SONAME.
  The PyreWire public API is unchanged.

## [1.0.3] - 2026-06-28

### Changed
- The bundled and validated wirelog ref moves from `v0.51.0` to
  `v0.52.0` at peeled SHA
  `da82a14a7e1472e33aa6ed753b3bc3dfe28a68ba`.
- The minimum compatible runtime wirelog version is raised from `0.44.0`
  to `0.52.0`. `MINIMUM_WIRELOG_VERSION` in the loader now rejects any
  libwirelog older than `0.52.0`, so source installs must provide a
  system `libwirelog` of `0.52.0` or newer. The PyreWire public API is
  unchanged.

## [1.0.2] - 2026-06-19

### Changed
- Bumped the pinned `actions/checkout` GitHub Action from v6 to v7 and
  `pypa/cibuildwheel` from v4.0.0 to v4.1.0 across the CI, wheels, and
  release workflows (#171, #172).

### Added
- Every Python source file now carries an
  `SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later` header, making
  PyreWire's dual license machine-discoverable for REUSE/SPDX tooling and
  downstream redistribution. A contract test enforces the header on all
  source files (#173).
- Expanded the Errors reference documentation: an overview, an error-code
  mapping table, and a usage example for the exception hierarchy.

This is a PyreWire-only maintenance release. The public API is unchanged,
and the bundled and validated wirelog ref remains `v0.51.0` at peeled SHA
`0c6e0cdaee7db069be5d8d896bb59bdcb15673e9` with the minimum compatible
runtime wirelog version remaining `0.44.0`.

## [1.0.1] - 2026-06-13

### Changed
- The bundled and validated wirelog ref moves from `v0.50.0` to
  `v0.51.0` at peeled SHA
  `0c6e0cdaee7db069be5d8d896bb59bdcb15673e9`. This is a wirelog-only
  rebuild: the PyreWire public API is unchanged and the minimum
  compatible runtime wirelog version remains `0.44.0`.

### Fixed
- A rule with a single `relation(...)` body atom now derives its head
  when the program also contains the recursive `edge`/`path` rules.
  Previously such one-condition rules (for example `requires_review(...)`
  and `warning(...)`) were silently missing from `EasySession.step()`
  results. The root cause was a wirelog evaluation bug — the iteration
  context was not reset for non-recursive strata — fixed upstream in
  wirelog#914 and first shipped in wirelog `v0.51.0`. PyreWire performs
  no rule evaluation of its own, so bumping the bundled engine is the
  fix (#165).

## [1.0.0] - 2026-05-27

### Added
- PyreWire 1.0.0 is the first stable release of the Python wrapper for
  wirelog. It establishes the supported public API boundary for the
  `pyrewire` package and marks v1.0.x as the security-supported release
  line.
- Stable top-level exports now include:
  - incremental session classes: `EasySession` and `Session`;
  - batch execution classes: `BatchProgram` and `Result`;
  - program and introspection wrappers: `Program`, `Schema`, `Column`,
    `Stratum`, and `IRNode`;
  - async wrappers: `AsyncEasySession`, `AsyncSession`, and
    `AsyncBatchProgram`;
  - IO adapter exports: `IOContext`, `register_adapter`,
    `unregister_adapter`, and `registered_schemes`;
  - compound wrappers: `Compound` and `CompoundArg`;
  - exported enums, errors, and helpers, including `ErrorCode`,
    `ColumnType`, `CompoundKind`, `IRNodeType`, `WirelogError`
    subclasses, `wirelog_version`, `build_config`, `Delta`, and
    `make_safe_print_delta`.
- Incremental session capabilities are validated against wirelog
  v0.50.0. `EasySession` and `Session` support step/snapshot workflows,
  and `AsyncSession` provides the async incremental session surface.

### Changed
- Package metadata is now versioned as `1.0.0` with the
  `Development Status :: 5 - Production/Stable` classifier.
- PyreWire follows semantic-versioning expectations for the stable
  public API. Backward-incompatible changes require a new major version;
  deprecated public APIs will remain available for at least one minor
  release before removal unless a security or correctness issue makes
  that impossible.
- The README quickstart and `docs/` now describe the v1 public API:
  `BatchProgram` for one-shot closure and `EasySession` / `Session` for
  incremental step/snapshot work. The old `Program`-builder examples
  were replaced with the supported APIs, and the README badges now
  match the `ci` and `docs` workflows (#122).
- GitHub release automation extracts this exact tagged changelog section
  for release notes instead of publishing the full changelog body.

### Support
- Supported Python versions are CPython 3.11, 3.12, 3.13, and 3.14.
  Python 3.10 is not supported by the v1.0 release line.
- Published wheels are built for Linux `manylinux_2_28` `x86_64`,
  macOS `arm64` only, and Windows `AMD64`.
- Wheels bundle `libwirelog`, so wheel installs do not require a
  separate wirelog installation.
- Source distributions do not bundle `libwirelog`. Source installs need
  a compatible system `libwirelog` discoverable by the loader, or an
  explicit `WIRELOG_LIB` path.
- PyreWire 1.0.0 is validated against wirelog v0.50.0 at peeled SHA
  `272edf3a24b25676f12c4b843d55510f5048dd2f`; the minimum compatible
  runtime wirelog version is 0.44.0. This wirelog release includes the
  recursive aggregation residue fix needed for the stable
  step/snapshot API.
- Release, test, and wheel automation runs on `ubuntu-24.04`,
  `macos-15`, and `windows-2025-vs2026` with Python 3.11-3.14.

## [0.41.0] - 2026-05-21

### Added
- FFI bootstrap (#2): libwirelog discovery and runtime version
  verification with `WirelogVersionUnavailableWarning` fallback for
  pre-#841 builds.
- Typed exception hierarchy (#4): `WirelogError` and subclasses,
  `check(rc)` helper, `error_string(rc)` with local fallback table.
- ctypes types / enums / callbacks (#3) and the shared libc
  allocator helper (#41).
- `EasySession` (#9): lifecycle, intern table, `insert` / `remove`,
  and the variadic `insert_sym` / `remove_sym` wrappers (#44).
  `set_delta_callback` / `step` / `snapshot` were not part of 0.41.0;
  they require wirelog#852 and a runtime wirelog `0.44.0` or newer.
  The later [1.0.0] release is validated against and bundles wirelog
  v0.50.0.
- `Session` (advanced, #21): backend selection, worker count,
  batched `insert` / `remove`, `step`, `snapshot`, `set_delta_callback`,
  one-way mode machine, NumPy zero-copy `insert_batch` / `remove_batch`
  (#22), `make_compound` (#23), `seed_intern`.
- `BatchProgram` + `Result` (#17 / #18): parse → optimize → evaluate,
  per-relation CSV write, schema-driven row decoding.
  `BatchProgram.load_all_facts` / `load_input_files` /
  `optimizer_debug` via the C-level stdout capture (#19).
- `Program` / `Schema` / `Stratum` (#14) with inline-fact extraction
  (#15) and `preview_inline_facts` + `insert_with_dedupe` (#47).
- `IRNode` lazy tree wrapper (#25) layered on the IR FFI bindings (#24).
- `@register_adapter` decorator for Python-defined IO adapters
  bridged to wirelog's ABI v2 (#26 + #27).
- `Compound` wrapper with weakref-based session-scope invalidation
  (#23); `CompoundBusyError` / `CompoundSaturatedError` surface
  through `check(rc)`.
- `AsyncEasySession`, `AsyncSession`, `AsyncBatchProgram` (#29) —
  asyncio proxies that run every wirelog call on a per-instance
  single-worker thread.
- mkdocs-material documentation site with mkdocstrings auto-rendered
  reference (#34) and a four-page semantics guide (#36).
- CI: lint gate (black / isort / flake8 / ruff / mypy) → test matrix
  (Ubuntu 24.04 / macOS-15 / Windows 2025 VS 2026 × py3.11-3.14) → 90 % coverage floor (#38 / #39 / #40).
- Distribution: MANIFEST.in excludes wirelog binaries from sdists
  (#51); wheel-bundling matrix and cibuildwheel config tracked in
  #30 / #31 / #32 / #33.

### Notes
- This release matches wirelog `v0.41.0`. The wheel bundles
  `libwirelog.so.1` (or the platform equivalent); no system install
  is required.
- Arrow zero-copy interop is **deferred** to a follow-up release.
  Tracked in #50.
- `EasySession.step` / `snapshot` and the `step` / `snapshot`
  mirrors on `AsyncEasySession` are not in 0.41.0 — they require
  wirelog#852. They are available in the later [1.0.0] line, whose
  validated wirelog ref is v0.50.0. Tracked in wirelog#859.

[Unreleased]: https://github.com/semantic-reasoning/PyreWire/compare/v1.2.0...HEAD
[1.2.0]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.4...v1.2.0
[1.1.4]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.3...v1.1.4
[1.1.3]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/semantic-reasoning/PyreWire/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.6...v1.1.1
[1.0.6]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.5...v1.0.6
[1.0.5]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.4...v1.0.5
[1.0.4]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.3...v1.0.4
[1.0.3]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.2...v1.0.3
[1.0.2]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/semantic-reasoning/PyreWire/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/semantic-reasoning/PyreWire/compare/v0.41.0...v1.0.0
[0.41.0]: https://github.com/semantic-reasoning/PyreWire/releases/tag/v0.41.0
