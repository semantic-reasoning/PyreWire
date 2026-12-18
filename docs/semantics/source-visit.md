# Source visit

<!-- docs-test: requires source_visit -->

`EasySession.source_visit` and `Session.source_visit` (wirelog >= 0.73.0)
pass the **host source** of a relation to a Python callback, one row at a
time, without evaluating anything. `source_rows` collects the same rows
into a list. For counts, key checks and symbol lookups without a
callback, see [Source inspection](source-inspection.md).

## Host source vs model

The host source of a relation is the set of rows the host inserted with
`insert` (or `insert_sym`, `insert_batch`, `insert_typed`) and has not
removed:

- For a rule head, only the rows the host put there. Rows derived by
  rules are **never** reported; use `step()` or `snapshot()` for the
  model.
- Inserts not yet evaluated count; removed rows do not.
- Each stored copy is one row, so a row inserted twice is visited twice.
- Rows arrive in an unspecified order.
- An `EasySession` that has not been built yet (no insert, remove, step,
  ...) visits no rows.

```python
from pyrewire import EasySession

SRC = """
.decl edge(a: symbol, b: symbol)
.decl reach(a: symbol, b: symbol)
reach(X, Y) :- edge(X, Y).
"""

with EasySession(SRC) as s:
    s.insert("edge", ["a", "b"])
    s.insert("reach", ["x", "y"])
    model = sorted(row for rel, row, diff in s.step() if rel == "reach")
    assert model == [("a", "b"), ("x", "y")]
    # The host source of the rule head holds only the inserted row.
    assert s.source_rows("reach", max_rows=100) == [("x", "y")]
```

A visit commits no session mode: it works before, between and after
`step()` or `snapshot()` calls.

## Supported relations

The relation must be user-declared, every column must be scalar `int64`
or `symbol`/`string`, and the program must contain no inline facts for
it. Otherwise the call raises:

- `SourceQueryUnsupportedError` for other column types (for example
  `float` or `int32`), a zero-width relation (`.decl z()`), a relation
  with inline facts, or a session with sealed or cold input;
- `SourceQueryUnknownRelationError` for an undeclared name, or a name
  starting with `$` or `__`.

A failure is never reported as an empty result. The zero-width case
holds for both session classes, before and after the session is built.

## The `max_rows` bound

`max_rows` is required and has no default. It bounds the rows visited:

- A relation with at most `max_rows` source rows completes.
- With more rows, the call raises `SourceQueryWorkLimitError` after
  `exc.visited == max_rows` callbacks already ran. The visit is not
  resumable; call again with a larger bound.
- `max_rows=0` succeeds only on an empty relation.

```python
from pyrewire import EasySession, SourceQueryWorkLimitError

with EasySession(".decl n(a: int64)\n") as s:
    for i in range(5):
        s.insert("n", [i])
    seen = []
    try:
        s.source_visit("n", seen.append, max_rows=3)
    except SourceQueryWorkLimitError as exc:
        assert exc.visited == 3
        assert len(seen) == 3
```

## The callback

The callback receives the decoded row as a tuple and runs on the calling
thread while the call is in progress.

- Returning `False` stops the visit; the result then has
  `complete=False`. Any other value, `None` included, continues.
- An exception raised by the callback stops the visit and propagates
  from `source_visit` unchanged.

```python
from pyrewire import EasySession, SourceVisitResult

with EasySession(".decl n(a: int64)\n") as s:
    for i in range(5):
        s.insert("n", [i])
    result = s.source_visit("n", lambda row: row[0] < 0, max_rows=100)
    assert result == SourceVisitResult(visited=1, complete=False)
```

While the callback runs, wirelog reserves the session. Every mutating,
evaluating or closing method of **that** session, and a nested
`source_visit`, raises `SourceQueryBusyError` and changes nothing.
`EasySession.intern`, `Session.seed_intern`, `preview_inline_facts`,
and other sessions stay usable.

```python
from pyrewire import EasySession

with EasySession(".decl n(a: int64)\n") as s:
    s.insert("n", [1])

    def visit(row):
        s.insert("n", [2])  # refused: the session is reserved
    # expected: SourceQueryBusyError
    s.source_visit("n", visit, max_rows=10)
```

Calling `close()` on the session from inside the callback is refused the
same way. This matters more than for other methods: in wirelog, closing
or destroying a session from inside its visit callback aborts the whole
process. PyreWire's check runs before the C call, so the process
survives.

## String columns

- `EasySession`: `symbol` columns come back as `str`, decoded through
  the session's intern table. An ID PyreWire never interned (a raw `int`
  the caller inserted) comes back as an `int`.
- `Session`: the advanced session has no forward intern API. `symbol`
  columns decode through the intern table you populate with
  `seed_intern(value, id)`; unseeded IDs come back as raw `int`s.

## Threading and lifetime

See also [Threading](threading.md).

- With the default `lock=True`, the visit holds the session lock for its
  whole duration. Other threads that use the same session wait until it
  returns. A callback that waits for another thread that uses the same
  session therefore deadlocks.
- With `lock=False`, a call from another thread during a visit raises
  `SourceQueryBusyError`. This check is best effort: there is no lock,
  so a race on `close()` can still reach the C library.
- `Session` borrows its `Program`. Closing that program from inside the
  callback frees memory the session still uses; do not do it.

## Version requirement

The visit entry points first ship in wirelog 0.73.0. The PyreWire loader
still accepts wirelog 0.52.0 and newer, so on an older runtime the package
imports normally and both methods raise `WirelogVersionError`.
