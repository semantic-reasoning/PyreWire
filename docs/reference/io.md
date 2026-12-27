# IO adapters

An adapter is a Python class that supplies the rows of an `.input` relation.
Batch programs run it; `EasySession` and `Session` do not load `.input`
relations.

```python
from pyrewire import BatchProgram
from pyrewire.io_adapter import register_adapter


@register_adapter("demo")
class Demo:
    def read(self, ctx):
        return [[1], [2]]


SRC = """
.decl n(a: int64)
.input n(io="demo", filename="unused")
.decl o(a: int64)
o(X) :- n(X).
"""

with BatchProgram.from_string(SRC) as program:
    print(program.evaluate().relation("o"))  # [(1,), (2,)]
```

## What `read()` must return

- Any iterable of rows: a list of lists, a 2-D NumPy array or a generator.
  `None` or no rows means that the relation is empty.
- Every row has `ctx.num_cols` cells. An `inline` compound column takes one cell
  per argument, so this can be more than the number of declared columns.
- A cell is converted with `int()`, so `"5"` and `2.9` load as `5` and `2`. It
  must fit in a signed 64-bit integer. For an unsigned value `h`, such as a
  hash, return `h - 2**64 if h >= 2**63 else h`.
- A `float` column takes the 64-bit pattern of the value as an integer, not a
  Python `float`.
- A `symbol` column takes an intern id: store what `ctx.intern_string()`
  returns, unchanged. 0 is a valid id. (With wirelog 0.73.0 it returned the
  id plus one.) If wirelog cannot intern the string, `ctx.intern_string()`
  raises [`WirelogInternError`][pyrewire.WirelogInternError], which fails
  the load with [`WirelogIOError`][pyrewire.WirelogIOError] (`__cause__`
  is the `WirelogInternError`).

If `read()` raises, or returns a row or cell that cannot be loaded, the load
fails with [`WirelogIOError`][pyrewire.WirelogIOError] and none of the rows are
used. The message names the adapter, the relation and the reason, and gives the
position of a bad cell as `row 1, column 0`, counted from 0. `__cause__` is the
exception behind it. `validate()` failures are reported the same way. After a
failed load, close the `BatchProgram` and create a new one.

`KeyboardInterrupt` and `SystemExit` are not wrapped, so Ctrl-C and `sys.exit()`
during a read stop the program as usual. With `AsyncBatchProgram`, a
`sys.exit()` in an adapter stops the event loop. Any other exception that a
signal handler raises during a read, such as a `TimeoutError` from a `SIGALRM`
handler, cannot be told apart from the adapter's own errors: it is in the
`__cause__` chain of a `WirelogIOError`. Outside a read it is raised as it is. See
[Signals and Ctrl-C](../semantics/threading.md#signals-and-ctrl-c).

`read()` can run more than once for one program, for example when
`load_input_files()` is called, so it must return the same rows each time. It
runs on the thread that loads the program; for `AsyncBatchProgram`, that is the
proxy's worker thread.

`ctx` is valid only during the call that received it. Using it later, such as
using the `ctx` of `validate()` in `read()`, raises `RuntimeError`.

## API

::: pyrewire.io_adapter.register_adapter

::: pyrewire.io_adapter.unregister_adapter

::: pyrewire.io_adapter.registered_schemes

::: pyrewire.io_adapter.IOContext
