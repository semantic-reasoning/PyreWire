# Compounds

A *compound* is a handle-backed side-relation entry. Wirelog assigns
each call to [`Session.make_compound`][pyrewire.session.Session.make_compound]
a fresh `uint64_t` handle that you can later reference by id.

## Session-local scope

!!! warning
    Compound handles are valid **only while the owning session is
    open**. Using a compound after its session has been closed is
    undefined behaviour on the C side; PyreWire's
    [`Compound`][pyrewire.compound.Compound] wrapper raises
    `ValueError` instead.

```python
# expected: ValueError after session close

from pyrewire import (
    BackendKind,
    ColumnType,
    CompoundArg,
    Program,
    Session,
)

prog = Program.from_string(".decl pair(x: int32, y: int32)\n")

s = Session(prog)
c = s.make_compound("pair", [
    CompoundArg(ColumnType.INT32, 1),
    CompoundArg(ColumnType.INT32, 2),
])
assert c.handle != 0
s.close()
try:
    _ = c.handle              # raises ValueError
except ValueError as e:
    print(f"refused as expected: {e}")
```

## Error codes

Two wirelog errors are worth surfacing explicitly:

- [`CompoundBusyError`][pyrewire.CompoundBusyError] —
  **transient.** Another worker holds the arena epoch; retry with
  backoff and the call usually succeeds.
- [`CompoundSaturatedError`][pyrewire.CompoundSaturatedError]
  — **escalated.** The compound arena's epoch is exhausted; the
  session must be reopened or the compound throughput reduced.

`make_compound` can also raise
[`MemoryBudgetError`][pyrewire.MemoryBudgetError] when wirelog's
managed-memory budget refuses the allocation; see
[Errors](../reference/errors.md#memory-budget-and-iteration-limit).

### Retry loop for CompoundBusyError

```python
import time
from pyrewire import (
    ColumnType,
    CompoundArg,
    CompoundBusyError,
    CompoundSaturatedError,
    Program,
    Session,
)

def make_compound_with_retry(s, functor, args, *, max_tries=5):
    delay = 0.001
    for _ in range(max_tries):
        try:
            return s.make_compound(functor, args)
        except CompoundBusyError:
            time.sleep(delay)
            delay *= 2
    raise

prog = Program.from_string(".decl pair(x: int32, y: int32)\n")
with Session(prog) as s:
    c = make_compound_with_retry(s, "pair", [
        CompoundArg(ColumnType.INT32, 1),
        CompoundArg(ColumnType.INT32, 2),
    ])
```

`CompoundSaturatedError` is **not** retryable — it signals that the
session has consumed every available epoch slot. Restart the session
or reduce the rate at which compounds are created.

## Argument values

`make_compound` checks every
[`CompoundArg`][pyrewire.compound.CompoundArg] before it calls wirelog,
so a refused argument creates no compound. The rules are the ones typed
rows follow:

| `type` | Accepted `value` | Otherwise |
|---|---|---|
| `INT64`, `STRING`, `INT32`, `BOOL` and other signed types | `-2**63 .. 2**63 - 1` | `ValueError` |
| `UINT32`, `UINT64` | `0 .. 2**64 - 1` | `ValueError` |
| `FLOAT` | nothing | `ValueError` |

- From `2**63` up, an unsigned value is sent as the same 64 bits in
  wirelog's signed field, so anything that reads it back as signed sees
  a negative number.
- The narrower width of `INT32`, `UINT32` and `BOOL` is not checked,
  by PyreWire or by wirelog: unlike a row, the compound keeps the 64-bit
  value as given, so `CompoundArg(ColumnType.INT32, 2**40)` is stored
  as `2**40`.
- wirelog's `make_compound` has no float lane and refuses a `FLOAT`
  argument. PyreWire raises `ValueError` before calling it.
- A float that names an exact integer, such as `3.0`, is accepted. Any
  other float raises `ValueError` rather than being truncated.
- A `str` or `bytes` value raises `TypeError`; see
  [String columns](#string-columns).

## String columns

For `STRING`-typed compound arguments, pass the **intern id** of the
string, not the string itself. With `EasySession`, intern through
`s.intern("alice")`; with `Session`, call `s.seed_intern("alice", id)`
for known pairs (the advanced API has no public forward-intern entry
point).
