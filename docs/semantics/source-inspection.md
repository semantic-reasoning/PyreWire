# Source inspection

<!-- docs-test: requires source_inspection -->

`source_count`, `source_key_exists`, `source_validate` and
`lookup_symbol` (wirelog >= 0.72.0), on both `EasySession` and
`Session`, answer targeted questions about the **host source** of a
relation without a callback. The host source is the same as for
[Source visit](source-visit.md): the rows the host inserted and has not
removed, never rows derived by rules. Nothing is evaluated, no session
mode is committed, and an `EasySession` that has not been built yet is
not built by these calls (every supported relation is empty then).

| Method | Answers |
|---|---|
| `source_count(relation, row, *, max_rows)` | How many host source rows equal `row` |
| `source_key_exists(relation, key, *, max_rows)` | Whether a host source row has `key` in its first column |
| `source_validate(relation, ncols=None)` | Whether `relation` can be inspected at `ncols` columns (default: the declared width), without reading a row |
| `lookup_symbol(text)` | The intern id of `text`, or `None`, without interning it |

`AsyncEasySession` and `AsyncSession` mirror all four, plus `source_rows`
and `source_visit` (see [Async sessions](source-visit.md#async-sessions)).

## Counting and keys

```python
from pyrewire import EasySession

SRC = """
.decl edge(a: symbol, b: symbol)
.decl reach(a: symbol, b: symbol)
reach(X, Y) :- edge(X, Y).
"""

with EasySession(SRC) as s:
    s.insert("edge", ["a", "b"])
    s.insert("edge", ["a", "b"])
    s.step()
    assert s.source_count("edge", ["a", "b"], max_rows=100) == 2
    # reach(a, b) was derived, never inserted.
    assert s.source_count("reach", ["a", "b"], max_rows=100) == 0
    assert s.source_key_exists("edge", "a", max_rows=100) is True
    assert s.source_key_exists("edge", "b", max_rows=100) is False
```

`max_rows` is required and bounds the rows examined. Counting needs the
whole source, and so does a `False` key answer; a `True` key answer may
come at the first match. When the bound is too small the call raises
`SourceQueryWorkLimitError`; nothing is resumable, so call again with a
larger bound. (A `str` the session never interned is answered without
reading rows, so the bound does not apply then; see below.)

```python
from pyrewire import EasySession, SourceQueryWorkLimitError

with EasySession(".decl n(a: int64, b: int64)\n") as s:
    for i in range(5):
        s.insert("n", [i, i])
    assert s.source_key_exists("n", 0, max_rows=1) is True
    try:
        s.source_key_exists("n", 99, max_rows=3)
    except SourceQueryWorkLimitError as exc:
        assert exc.max_rows == 3
```

## Supported relations and errors

The rules are the same as for a visit: user-declared relations whose
columns are all `int64` or `symbol`/`string`, with no inline facts in the
program. Other relations, including a zero-width relation
(`.decl z()`), raise `SourceQueryUnsupportedError` in both session
classes; undeclared names, and names starting with `$` or `__`, raise
`SourceQueryUnknownRelationError`. A row of the wrong width, or a
`symbol` lane holding an id that was never interned, raises the base
`SourceQueryError` with `status == SourceQueryStatus.INVALID_ARGUMENT`.
A failure is never reported as 0 or `False`. `source_count` cannot
express the empty row of a zero-width relation: an empty `row` raises
`ValueError` before reaching wirelog.

```python
from pyrewire import EasySession

with EasySession('.decl color(name: symbol)\ncolor("red").\n') as s:
    # expected: SourceQueryUnsupportedError
    s.source_validate("color")
```

## Values and interning

Row values and keys encode the way `insert` encodes them, with one
difference: a `str` is **looked up** in the intern table, never interned.
Inspecting therefore never grows the intern table. A `str` the session
has never interned has no id, so no row holds it in a `symbol` column:
the answer is 0 or `False` -- after `source_validate(relation, len(row))`
succeeds, so an invalid call still raises. When one such string is
present, the other values are not checked.

```python
from pyrewire import EasySession

with EasySession(".decl edge(a: symbol, b: symbol)\n") as s:
    s.insert("edge", ["a", "b"])
    assert s.lookup_symbol("zebra") is None
    assert s.source_count("edge", ["zebra", "b"], max_rows=100) == 0
    # Still not interned: inspection never adds symbols.
    assert s.lookup_symbol("zebra") is None
```

`source_validate` succeeding together with `lookup_symbol` returning
`None` proves that no host row of the relation holds that symbol in a
`symbol` column. The two
calls must happen while you own the session, with nothing interning in
between: `intern`, an insert of a new string, or a `step` whose rules
build strings can all add symbols.

- `EasySession`: `int`, `bool` and `float` values encode as for
  `insert`; a `str` is looked up.
- On an `int64` column a `str` stands for its intern id, exactly as in
  `insert`. Before the string is interned the answer is 0 or `False`,
  but it can change once something interns it, with no change to the
  source. Pass ints for `int64` columns.
- `Session`: values are integers (`operator.index`, so NumPy integers
  work), with `symbol` columns as intern ids; a `str` is looked up in
  the program's intern table. That table holds the symbols of the
  program's inline facts and is shared by every session of the same
  `Program`. `seed_intern` only fills a Python-side decode cache and is
  not consulted.

## Inside a visit callback

While a `source_visit` callback runs, every inspection call on the same
session raises `SourceQueryBusyError`, `lookup_symbol` included --
even though `EasySession.intern` and `symbol_text` still work there.
Other sessions are unaffected.

## Version requirement

The inspection entry points first ship in wirelog 0.72.0 (the visit in
0.73.0). The oldest version PyreWire loads is 0.74.0, so every supported
engine has both. Importing PyreWire with an older libwirelog raises
`WirelogVersionError`.
