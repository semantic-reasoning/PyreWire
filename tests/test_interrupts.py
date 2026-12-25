# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""A signal that arrives while wirelog's C code runs must not be lost (#230).

No test depends on timing. `PyErr_SetInterruptEx` marks a signal as received,
and `list(map(operator.call, ...))` runs it and the wirelog function without a
bytecode in between, so the handler runs at the first instruction of the next
callback.
"""

from __future__ import annotations

import copy
import ctypes
import gc
import operator
import os
import pickle
import signal
import sys
import threading
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from pyrewire import BatchProgram, EasySession, Program, Session, WirelogError, io_adapter
from pyrewire import session as session_module
from pyrewire._core import _libc, callbacks, escapes
from pyrewire._core.callbacks import CallbackHandle
from pyrewire._core.errors import ExecError, WirelogIOError
from pyrewire._core.escapes import call_c, interrupted
from pyrewire._core.intern import InternTable
from pyrewire._ffi import LIB
from pyrewire._ffi._owned import OwnedHandle, OwnedSession

_set_interrupt = ctypes.pythonapi.PyErr_SetInterruptEx
_set_interrupt.argtypes = [ctypes.c_int]

# The same function in the shape of an adapter's `validate`.
_interrupt_in_validate = ctypes.PYFUNCTYPE(
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_void_p,
    ctypes.c_void_p,
    ctypes.c_size_t,
    ctypes.c_void_p,
)(("PyErr_SetInterruptEx", ctypes.pythonapi))

SIGINT = partial(_set_interrupt, int(signal.SIGINT))
SIGTERM = partial(_set_interrupt, int(signal.SIGTERM))


class Handled(Exception):
    """Raised by the SIGTERM handler."""


def _raise_handled(_signum: int, _frame: Any) -> None:
    raise Handled


# What the tests of this module may leave allocated in the pytest process. The
# tests that leak more run in their own process (`own_process`, #250).
VM_BUDGET_MB = 1024


def _vm_size_mb() -> int | None:
    """The reserved virtual memory of this process, where Linux reports it."""
    try:
        with open("/proc/self/status", encoding="ascii") as status:
            for line in status:
                if line.startswith("VmSize:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    return None


@pytest.fixture(autouse=True, scope="module")
def vm_budget() -> Iterator[None]:
    """Fail if the module leaves more than `VM_BUDGET_MB` reserved.

    Windows commits what a leaked session or executor reserves, so a leak that
    is harmless on Linux can exhaust a Windows runner; Linux reports it here.
    The first session starts wirelog's worker threads, so start one first.
    A child that runs one `own_process` test is expected to leak, and has no
    later tests to harm.
    """
    if os.environ.get("PYREWIRE_TEST_IN_OWN_PROCESS"):  # see tests/conftest.py
        yield
        return
    with EasySession(SRC) as session:
        session.step()
    before = _vm_size_mb()
    yield
    after = _vm_size_mb()
    if before is not None and after is not None:
        assert (
            after - before <= VM_BUDGET_MB
        ), f"{after - before} MB left reserved; mark the leaking test own_process"


@pytest.fixture(autouse=True)
def handlers() -> Iterator[None]:
    """Own handlers, because a background job starts with SIGINT ignored.

    The collector is off, because a `__del__` it runs could take the signal.
    """
    gc.collect()
    gc.disable()
    hook = sys.unraisablehook
    old = [
        (number, signal.signal(number, handler))
        for number, handler in (
            (signal.SIGINT, signal.default_int_handler),
            (signal.SIGTERM, _raise_handled),
        )
    ]
    yield
    gc.enable()
    for number, handler in old:
        signal.signal(number, handler)
    assert sys.unraisablehook is hook


def _in_c(*functions: Callable[[], Any]) -> list[Any]:
    """Call the functions in turn without running a bytecode in between."""
    return list(map(operator.call, functions))


@pytest.fixture
def pending(monkeypatch) -> Callable[..., None]:
    """Make the next call of a wirelog function start with signals pending."""

    def arm(name: str, *signals: Callable[[], Any]) -> None:
        real = getattr(LIB, name)

        def fake(*args: Any) -> Any:
            monkeypatch.setattr(LIB, name, real)
            return _in_c(*signals, partial(real, *args))[-1]

        monkeypatch.setattr(LIB, name, fake)

    return arm


SRC = ".decl n(a: int64)\n.decl o(a: int64)\no(X) :- n(X).\n"
FACTS = SRC + "n(1). n(2). n(3).\n"


def _easy() -> EasySession:
    session = EasySession(SRC)
    for value in range(3):
        session.insert("n", [value])
    return session


def _session() -> Session:
    session = Session(Program.from_string(SRC))
    session.insert("n", [[0], [1], [2]])
    return session


def _facts() -> Session:
    return Session(Program.from_string(FACTS))


CALLS = {
    "easy step": (_easy, "wirelog_easy_step", lambda s: s.step()),
    "easy snapshot": (_easy, "wirelog_easy_snapshot", lambda s: s.snapshot("o")),
    "easy source_rows": (
        _easy,
        "wirelog_easy_source_visit",
        lambda s: s.source_rows("n", max_rows=9),
    ),
    "step": (_session, "wirelog_session_step", lambda s: s.step()),
    "step_typed": (_session, "wirelog_session_step", lambda s: s.step_typed()),
    "snapshot": (_facts, "wirelog_session_snapshot", lambda s: s.snapshot()),
    "snapshot_typed": (_facts, "wirelog_session_snapshot_typed", lambda s: s.snapshot_typed()),
    "source_visit": (
        _session,
        "wirelog_session_source_visit",
        lambda s: s.source_visit("n", lambda row: None, max_rows=9),
    ),
}


@pytest.mark.parametrize(
    ("signals", "expected"),
    [
        ((SIGINT,), KeyboardInterrupt),
        ((SIGTERM,), Handled),
        # Python handles the lower number first on every platform.
        ((SIGTERM, SIGINT), KeyboardInterrupt),
    ],
    ids=["sigint", "sigterm", "both"],
)
@pytest.mark.parametrize("call", CALLS)
def test_a_signal_during_the_call_raises(reports, pending, call, signals, expected):
    make, function, run = CALLS[call]
    with make() as session:
        pending(function, *signals)
        with pytest.raises(expected):
            run(session)
        if len(signals) == 2:  # SIGTERM may stay pending until now
            try:
                SIGTERM()
            except Handled:
                pass
        # The session is usable; a visit or a snapshot starts over.
        if "step" not in call:
            assert run(session)


def test_the_delta_of_an_interrupted_step_is_lost(pending):
    with _easy() as session:
        pending("wirelog_easy_step", SIGINT)
        with pytest.raises(KeyboardInterrupt):
            session.step()
        session.insert("n", [9])
        assert session.step() == [("o", (9,), 1)]


@pytest.mark.parametrize("kind", ["delta", "tuple", "source_row"])
@pytest.mark.parametrize("position", range(4))
def test_any_row_may_be_interrupted(kind, position):
    seen: list[Any] = []
    cb = CallbackHandle(kind, lambda row: seen.append(row) is None)
    lanes = (ctypes.c_int64 * 1)(7)
    head: tuple[Any, ...] = () if kind == "source_row" else (b"r",)
    tail: tuple[Any, ...] = (1, cb.user_data) if kind != "delta" else (1, 1, cb.user_data)
    row = partial(cb.fn, *head, lanes, *tail)
    calls = [row] * 4
    calls.insert(position, SIGINT)
    try:
        with pytest.raises(KeyboardInterrupt):
            call_c(_in_c, *calls)
        # No user code runs after the interrupt.
        assert len(seen) == (position if kind == "source_row" else 0)
    finally:
        cb.close()


ADAPTER_SRC = """
.decl n(a: int64)
.input n(io="interrupted", filename="x")
.decl m(a: int64)
.input m(io="interrupted", filename="x")
.decl o(a: int64)
o(X) :- n(X), m(X).
"""


@pytest.fixture
def reads(monkeypatch) -> Iterator[list[str]]:
    """Register an adapter whose `validate` leaves SIGINT pending."""
    names: list[str] = []

    def build(_instance: Any, _scheme: str = "") -> Any:
        function = partial(_interrupt_in_validate, int(signal.SIGINT))
        return io_adapter._validate_field_cfunctype()(function)

    monkeypatch.setattr(io_adapter, "_build_validate_cfunc", build)

    @io_adapter.register_adapter("interrupted")
    class _Adapter:
        def read(self, ctx: Any) -> Any:
            names.append(ctx.relation_name)
            return [[1]]

    yield names
    io_adapter.unregister_adapter("interrupted")


def test_an_interrupt_at_the_start_of_read_raises(reports, reads):
    with BatchProgram.from_string(ADAPTER_SRC) as program:
        with pytest.raises(KeyboardInterrupt):
            program.evaluate()
        assert not program._executor.value
    assert reads == []


@pytest.mark.parametrize("method", ["evaluate", "load_input_files"])
def test_an_interrupted_adapter_load_raises(monkeypatch, pending, method):
    names: list[str] = []

    @io_adapter.register_adapter("interrupted")
    class _Adapter:
        def read(self, ctx: Any) -> Any:
            names.append(ctx.relation_name)
            return [[1]]

    try:
        with BatchProgram.from_string(ADAPTER_SRC) as program:
            if method == "load_input_files":
                program._ensure_executor()
                names.clear()
                pending("wirelog_load_input_files", SIGINT)
            else:
                pending("wirelog_executor_create", SIGINT)
            with pytest.raises(KeyboardInterrupt):
                getattr(program, method)()
    finally:
        io_adapter.unregister_adapter("interrupted")
    assert names == []  # no adapter ran after the interrupt


def test_a_result_is_undone_when_the_call_is_interrupted():
    undone: list[Any] = []
    cb = CallbackHandle("tuple")
    row = partial(cb.fn, b"r", (ctypes.c_int64 * 1)(7), 1, cb.user_data)
    with pytest.raises(KeyboardInterrupt):
        call_c(_in_c, SIGINT, row, undo=undone.append)
    assert len(undone) == 1
    cb.close()


class _FailingDel:
    def __del__(self) -> None:
        raise RuntimeError("del")


def _drop() -> str:
    _FailingDel()
    return "result"


def _drop_in_thread() -> str:
    thread = threading.Thread(target=_drop)
    thread.start()
    thread.join()
    return "result"


@pytest.mark.parametrize("function", [_drop, _drop_in_thread])
def test_other_reports_reach_the_installed_hook(monkeypatch, function):
    reports: list[str] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda r: reports.append(str(r.exc_value)))
    assert call_c(function) == "result"
    assert reports == ["del"]


def test_a_hook_saved_during_a_call_still_works(monkeypatch):
    reports: list[str] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda r: reports.append(str(r.exc_value)))
    saved = call_c(lambda: sys.unraisablehook)
    monkeypatch.setattr(sys, "unraisablehook", saved)
    _drop()
    call_c(_drop)
    assert reports == ["del", "del"]


def test_a_hook_installed_during_a_call_stays(monkeypatch):
    monkeypatch.setattr(sys, "unraisablehook", sys.unraisablehook)
    hook = print
    call_c(lambda: setattr(sys, "unraisablehook", hook))
    assert sys.unraisablehook is hook


class StopWorker(Exception):
    """Injected into a worker thread."""


def _row_call(cb: CallbackHandle) -> Callable[[], Any]:
    head: tuple[Any, ...] = () if cb.kind == "source_row" else (b"r",)
    tail: tuple[Any, ...] = (1, 1) if cb.kind == "delta" else (1,)
    return partial(cb.fn, *head, (ctypes.c_int64 * 1)(7), *tail, cb.user_data)


@pytest.fixture
def reports(monkeypatch) -> list[str]:
    """Collect what reaches the hook that the application installed."""
    names: list[str] = []
    monkeypatch.setattr(
        sys, "unraisablehook", lambda report: names.append(type(report.exc_value).__name__)
    )
    return names


def test_ctrl_c_wins_over_an_exception_that_escaped_before_it(reports):
    """Otherwise `except Handled: retry` would swallow Ctrl-C."""
    cb = CallbackHandle("delta")
    row = _row_call(cb)
    with pytest.raises(KeyboardInterrupt):
        call_c(_in_c, SIGTERM, row, SIGINT, row)
    assert reports == ["Handled"]
    cb.close()


def test_an_exception_that_escaped_after_ctrl_c_is_reported(reports):
    cb = CallbackHandle("delta")
    row = _row_call(cb)
    with pytest.raises(KeyboardInterrupt):
        call_c(_in_c, SIGINT, row, SIGTERM, row)
    assert reports == ["Handled"]
    cb.close()


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_a_stored_stop_wins_over_an_escaped_exception(reports, stop):
    """The stop arrived inside a callback, so the callback stored it."""

    def visitor(_row: Any) -> bool:
        raise stop

    cb = CallbackHandle("source_row", visitor)
    row = _row_call(cb)
    with pytest.raises(stop) as caught:
        call_c(_in_c, row, SIGTERM, row, stored=cb.take_error)
    assert "Handled" in caught.value.__notes__[0]
    assert cb.drain() == []
    cb.close()


def test_an_escaped_exception_wins_over_a_stored_one():
    def visitor(_row: Any) -> bool:
        raise ValueError("stored")

    cb = CallbackHandle("source_row", visitor)
    row = _row_call(cb)
    with pytest.raises(Handled) as caught:
        call_c(_in_c, row, SIGTERM, row, stored=cb.take_error)
    assert "ValueError: stored" in caught.value.__notes__[0]
    cb.close()


def test_ctrl_c_wins_over_an_exception_raised_after_the_last_callback():
    cb = CallbackHandle("delta")

    def after() -> None:
        raise Handled

    with pytest.raises(KeyboardInterrupt):
        call_c(_in_c, SIGINT, _row_call(cb), after)
    cb.close()


def test_a_stored_ctrl_c_is_not_replaced_by_a_later_exception(monkeypatch):
    errors: list[BaseException] = [KeyboardInterrupt(), Handled()]

    def decode(_row: Any) -> Any:
        raise errors.pop(0)

    monkeypatch.setattr(callbacks, "decode_typed_row", decode)
    cb = CallbackHandle("typed_delta")
    row = callbacks.OnTypedTupleFn
    descriptor = row._argtypes_[1]._type_()
    for _ in range(2):
        cb.fn(b"r", ctypes.pointer(descriptor), 1, cb.user_data)
    with pytest.raises(KeyboardInterrupt):
        cb.drain()
    cb.close()


def test_an_exception_in_a_callback_of_another_thread_is_not_raised(reports):
    """The hook sees every thread, but the main thread's call succeeded."""
    worker_cb = CallbackHandle("delta")
    main_cb = CallbackHandle("source_row", lambda _row: True)
    results: list[Any] = []

    def worker() -> None:
        inject = partial(
            ctypes.pythonapi.PyThreadState_SetAsyncExc,
            ctypes.c_ulong(threading.get_ident()),
            ctypes.py_object(StopWorker),
        )
        _in_c(inject, _row_call(worker_cb))

    def call() -> str:
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        results.append(_row_call(main_cb)())  # not refused either
        return "result"

    assert call_c(call) == "result"
    assert results == [True]
    assert reports == ["StopWorker"]
    worker_cb.close()
    main_cb.close()


def test_a_nested_call_raises_its_own_interrupt():
    inner_cb = CallbackHandle("delta")
    outcome: list[str] = []

    def visitor(_row: Any) -> bool:
        with pytest.raises(KeyboardInterrupt):
            call_c(_in_c, SIGINT, _row_call(inner_cb))
        outcome.append("raised inside")
        return True

    outer_cb = CallbackHandle("source_row", visitor)
    row = _row_call(outer_cb)
    assert call_c(_in_c, row, row) == [True, True]
    assert outcome == ["raised inside"] * 2
    inner_cb.close()
    outer_cb.close()


def test_a_nested_call_keeps_its_exceptions_from_the_outer_call(reports):
    inner_cb = CallbackHandle("delta")
    inner_row = _row_call(inner_cb)

    def visitor(_row: Any) -> bool:
        with pytest.raises(KeyboardInterrupt):
            call_c(_in_c, SIGINT, inner_row, SIGTERM, inner_row)
        return True

    outer_cb = CallbackHandle("source_row", visitor)
    row = _row_call(outer_cb)
    assert call_c(_in_c, row, row) == [True, True]
    assert reports == ["Handled"] * 2
    inner_cb.close()
    outer_cb.close()


def test_a_replaced_error_is_noted():
    """Also when the call is made while another exception is handled."""

    def visitor(_row: Any) -> bool:
        raise ValueError("user bug")

    cb = CallbackHandle("source_row", visitor)
    row = _row_call(cb)
    with pytest.raises(KeyboardInterrupt) as caught:
        try:
            raise LookupError
        except LookupError:
            call_c(_in_c, row, SIGINT, row, stored=cb.take_error)
    assert [note.split(": ", 1)[1] for note in caught.value.__notes__] == ["ValueError: user bug"]
    cb.close()


def test_an_exception_that_refuses_a_note_is_raised():
    @dataclass(frozen=True)
    class Frozen(Exception):
        text: str

    def visitor(_row: Any) -> bool:
        raise ValueError("stored")

    def after() -> None:
        raise Frozen("after the last callback")

    cb = CallbackHandle("source_row", visitor)
    with pytest.raises(Frozen):
        call_c(_in_c, _row_call(cb), after, stored=cb.take_error)
    cb.close()


def test_an_exception_raised_twice_is_not_noted_on_itself():
    error = Handled()

    def visitor(_row: Any) -> bool:
        raise error

    def after() -> None:
        raise error

    cb = CallbackHandle("source_row", visitor)
    with pytest.raises(Handled) as caught:
        call_c(_in_c, _row_call(cb), after, stored=cb.take_error)
    assert not hasattr(caught.value, "__notes__")
    cb.close()


def test_a_hook_that_exits_does_not_change_the_result(monkeypatch):
    """Python ignores it too when it calls the hook itself."""
    fallback: list[Any] = []

    def leave(_report: Any) -> None:
        raise SystemExit(3)

    monkeypatch.setattr(sys, "unraisablehook", leave)
    monkeypatch.setattr(sys, "__unraisablehook__", fallback.append)
    assert call_c(_drop) == "result"
    assert len(fallback) == 1


def test_each_report_is_examined_once(reports, monkeypatch):
    """A visitor that leaves one report per row must not get slower."""
    examined: list[Any] = []
    real = escapes._callback_frame
    monkeypatch.setattr(
        escapes, "_callback_frame", lambda report: examined.append(report) or real(report)
    )
    during: list[int] = []

    def visitor(_row: Any) -> bool:
        _drop()
        during.append(len(examined))
        return True

    cb = CallbackHandle("source_row", visitor)
    call_c(_in_c, *[_row_call(cb)] * 5)
    assert during == [0, 1, 2, 3, 4]
    assert reports == ["RuntimeError"] * 5
    cb.close()


def test_interrupted_is_false_outside_a_call():
    assert not interrupted()


def test_events_of_an_interrupted_step_do_not_reach_the_next(monkeypatch):
    with _easy() as session:
        session.step()
        real = CallbackHandle.drain

        def drain(self: CallbackHandle) -> Any:
            monkeypatch.setattr(CallbackHandle, "drain", real)
            raise KeyboardInterrupt

        session.insert("n", [8])
        monkeypatch.setattr(CallbackHandle, "drain", drain)
        with pytest.raises(KeyboardInterrupt):
            session.step()
        session.insert("n", [9])
        assert session.step() == [("o", (9,), 1)]


def test_a_step_that_fails_does_not_pass_its_events_on(monkeypatch):
    real = LIB.wirelog_easy_step

    def failing(handle: Any) -> int:
        monkeypatch.setattr(LIB, "wirelog_easy_step", real)
        real(handle)
        return 1

    with _easy() as session:
        monkeypatch.setattr(LIB, "wirelog_easy_step", failing)
        with pytest.raises(WirelogError):
            session.step()
        session.insert("n", [9])
        assert session.step() == [("o", (9,), 1)]


def test_a_stored_ctrl_c_wins_in_an_adapter_load(reports):
    """As above, for the exception that an adapter callback records."""
    cb = CallbackHandle("delta")
    with io_adapter.capture_adapter_failure() as failure:
        failure.record("first", ValueError())
        failure.record("stop", KeyboardInterrupt())
        failure.record("later", ValueError())
        with pytest.raises(KeyboardInterrupt):
            call_c(_in_c, SIGTERM, _row_call(cb), stored=failure.take_error)
        failure.raise_if_set()  # nothing is left
    cb.close()


# --- windows in Python code around the call -------------------------------


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("run", ["step", "set_delta_callback"])
def test_an_interrupted_registration_is_repeated(monkeypatch, run, after):
    """Otherwise every later step() returns no rows."""
    real = LIB.wirelog_easy_set_delta_cb

    def interrupted(*args: Any) -> Any:
        monkeypatch.setattr(LIB, "wirelog_easy_set_delta_cb", real)
        if after:
            real(*args)
        raise KeyboardInterrupt

    with _easy() as session:
        monkeypatch.setattr(LIB, "wirelog_easy_set_delta_cb", interrupted)
        with pytest.raises(KeyboardInterrupt):
            session.step() if run == "step" else session.set_delta_callback(print)
        assert len(session.step()) == 3


@pytest.mark.parametrize("make", [_easy, _session])
def test_an_interrupted_unregistration_is_complete(monkeypatch, make):
    name = "wirelog_easy_set_delta_cb" if make is _easy else "wirelog_session_set_delta_cb"
    real = getattr(LIB, name)

    def interrupted(*args: Any) -> Any:
        monkeypatch.setattr(LIB, name, real)
        real(*args)
        raise KeyboardInterrupt

    with make() as session:
        session.set_delta_callback(lambda *event: None)
        monkeypatch.setattr(LIB, name, interrupted)
        with pytest.raises(KeyboardInterrupt):
            session.set_delta_callback(None)
        assert len(session.step()) == 3


def test_a_handler_exception_is_not_taken_for_an_unknown_symbol(monkeypatch):
    with EasySession(SRC.replace("int64", "symbol")) as session:
        session.insert("n", ["a"])

        def lookup(_id: int) -> str:
            raise Handled

        monkeypatch.setattr(session._intern, "lookup", lookup)
        with pytest.raises(Handled):
            session.step()


class _InterruptedText(Exception):
    def __str__(self) -> str:
        raise KeyboardInterrupt


@pytest.mark.parametrize("method", ["read", "validate"])
def test_an_interrupt_while_a_failure_is_reported_raises(method):
    def fail(_self: Any, _ctx: Any) -> Any:
        raise _InterruptedText

    methods = {"read": lambda _self, _ctx: [[1]], method: fail}
    io_adapter.register_adapter("interrupted")(type("A", (), methods))
    try:
        with BatchProgram.from_string(ADAPTER_SRC) as program:
            with pytest.raises(KeyboardInterrupt):
                program.evaluate()
    finally:
        io_adapter.unregister_adapter("interrupted")


def test_a_stop_is_kept_when_reporting_it_fails(monkeypatch):
    """An ordinary exception from a signal handler arrives after Ctrl-C."""

    def fail(_exc: BaseException) -> str:
        raise Handled

    def read(_self: Any, _ctx: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(io_adapter, "_reason", fail)
    io_adapter.register_adapter("interrupted")(type("A", (), {"read": read}))
    try:
        with BatchProgram.from_string(ADAPTER_SRC) as program:
            with pytest.raises(KeyboardInterrupt):
                program.evaluate()
    finally:
        io_adapter.unregister_adapter("interrupted")


# --- locks an interrupt could leave held ----------------------------------


def test_no_module_lock_is_taken():
    """An interrupt on CPython 3.14 can leave a lock held for good."""
    for module in (callbacks, _libc):
        locks = [
            name
            for name, value in vars(module).items()
            if isinstance(value, (type(threading.Lock()), type(threading.RLock())))
        ]
        assert locks == []


def test_a_known_symbol_needs_no_lock():
    with EasySession(SRC) as session:
        symbol = session.intern("a")
        found: list[Any] = []

        def use() -> None:
            found.append(session._intern.lookup(symbol))
            found.append(session._intern.intern("a"))

        with session._intern._lock:
            thread = threading.Thread(target=use, daemon=True)
            thread.start()
            thread.join(10)
        assert found == ["a", symbol]


# The C function as a trace function: it marks SIGINT as received and runs no
# bytecode, so the handler runs at the next place where Python checks.
_interrupt_when_traced = ctypes.PYFUNCTYPE(
    None, ctypes.py_object, ctypes.py_object, ctypes.py_object
)(("PyErr_SetInterrupt", ctypes.pythonapi))


def _signal_at(position: int, function: Callable[[], Any]) -> bool:
    """Receive SIGINT at one bytecode of the package while `function` runs.

    Unlike an exception from the trace function itself, the signal is handled
    only where CPython checks for signals. Returns whether that bytecode exists.
    """
    package = str(Path(io_adapter.__file__).parent)
    seen = 0

    def untrace(frame: Any) -> None:
        while frame is not None:
            frame.f_trace = None
            frame = frame.f_back
        sys.settrace(before)

    def handler(_signum: int, frame: Any) -> None:
        untrace(frame)
        raise KeyboardInterrupt

    def trace(frame: Any, event: str, _arg: Any) -> Any:
        nonlocal seen
        if not frame.f_code.co_filename.startswith(package):
            return None
        frame.f_trace_opcodes = True
        if event == "opcode":
            seen += 1
        if seen < position:
            return trace
        while frame is not None:
            if frame.f_trace is not None:
                frame.f_trace = _interrupt_when_traced
            frame = frame.f_back
        return _interrupt_when_traced

    before = sys.gettrace()
    signal.signal(signal.SIGINT, handler)
    try:
        sys.settrace(trace)
        function()
    except KeyboardInterrupt:
        pass
    finally:  # Python 3.12 can lose what the handler restored
        sys.settrace(before)
    return seen >= position


def _free_for_another_thread(lock: Any) -> bool:
    found: list[bool] = []

    def probe() -> None:
        found.append(lock.acquire(blocking=False))
        if found[0]:
            lock.release()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join()
    return found[0]


LOCKED: dict[str, tuple[Callable[[], Any], Callable[[Any], Any]]] = {
    "EasySession.insert": (lambda: EasySession(SRC), lambda s: s.insert("n", [1])),
    "EasySession.close": (lambda: EasySession(SRC), lambda s: s.close()),
    "Session.insert": (
        lambda: Session(Program.from_string(SRC)),
        lambda s: s.insert("n", [[1]]),
    ),
    "Session.close": (lambda: Session(Program.from_string(SRC)), lambda s: s.close()),
    "InternTable.intern": (lambda: InternTable(lambda _: 7), lambda t: t.intern("a")),
    "InternTable.remember": (lambda: InternTable(lambda _: 7), lambda t: t.remember(7, "a")),
}


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("call", LOCKED)
def test_an_interrupt_at_any_bytecode_leaves_the_lock_as_it_was(reports, call, nested):
    """With a plain `RLock` this fails on 3.14 and 3.15 (#235).

    Python 3.15 itself is fixed, but its fix does not work while bytecodes are
    traced, as they are here.
    """
    make, use = LOCKED[call]
    _signal_at(10**9, partial(use, make()))  # 3.12 traces no bytecode of the first run
    position = 0
    found = True
    while found:
        position += 1
        obj = make()
        lock = obj._lock
        if nested:
            lock.acquire()
        found = _signal_at(position, partial(use, obj))
        if nested:
            assert not _free_for_another_thread(lock), f"released at bytecode {position}"
            lock.release()
        assert _free_for_another_thread(lock), f"left held at bytecode {position}"
    assert position > 10


@pytest.mark.parametrize("kind", ["EasySession", "Session"])
def test_a_session_uses_the_rlock_that_a_tool_put_in_place(monkeypatch, kind):
    """gevent, eventlet and profilers replace `threading.RLock`, also after the import.

    Under gevent and eventlet the C lock would not keep two greenlets apart. A
    profiler's lock can be a wrapper whose class cannot be subclassed.
    """
    calls: list[str] = []

    class Wrapper:
        def __init__(self, lock: Any) -> None:
            self.lock = lock

        def acquire(self, *args: Any, **kwargs: Any) -> bool:
            calls.append("acquire")
            return self.lock.acquire(*args, **kwargs)

        def release(self) -> None:
            calls.append("release")
            self.lock.release()

        __enter__ = acquire

        def __exit__(self, *_exc: object) -> None:
            self.release()

    original = threading.RLock
    monkeypatch.setattr(threading, "RLock", lambda: Wrapper(original()))
    session = CLOSES[kind][0]()
    monkeypatch.undo()
    calls.clear()
    with session._lock:
        assert calls == ["acquire"]
        assert not _free_for_another_thread(session._lock)
    assert calls[-1] == "release"
    session.close()
    assert calls.count("acquire") == calls.count("release") + 1  # the probe's failed try


# --- creating and freeing wirelog objects (#232, #234) ---------------------


def _loaded() -> BatchProgram:
    program = BatchProgram.from_string(FACTS)
    program.load_all_facts()
    return program


def _with_delta_callback(session: Any) -> Any:
    session.set_delta_callback(lambda *_: None)
    return session


# make, the function that frees the object, a call that a closed object refuses
CLOSES = {
    "Program": (
        lambda: Program.from_string(FACTS),
        "wirelog_program_free",
        lambda p: p.schema("n"),
    ),
    "EasySession": (
        lambda: _with_delta_callback(_easy()),
        "wirelog_easy_close",
        lambda s: s.step(),
    ),
    "Session": (
        lambda: _with_delta_callback(_session()),
        "wirelog_session_destroy",
        lambda s: s.step(),
    ),
    "BatchProgram": (_loaded, "wirelog_executor_free", lambda b: b.evaluate()),
    "Result": (lambda: _loaded().evaluate(), "wirelog_result_free", lambda r: r.cardinality("o")),
}


@pytest.fixture
def freed(monkeypatch) -> dict[str, list[int]]:
    """Record the address in every call of a free function."""
    calls: dict[str, list[int]] = {}

    def record(name: str) -> None:
        real = getattr(LIB, name)
        addresses = calls[name] = []

        def free(handle: Any) -> None:
            addresses.append(handle.value)
            real(handle)

        monkeypatch.setattr(LIB, name, free)

    for name in {"wirelog_program_free"} | {free for _, free, _ in CLOSES.values()}:
        record(name)
    return calls


def _interrupt(monkeypatch: Any, name: str, *, after: bool) -> None:
    """Interrupt the next call of a wirelog function, before or after it runs."""
    real = getattr(LIB, name)

    def fake(*args: Any) -> None:
        monkeypatch.setattr(LIB, name, real)
        _in_c(*([partial(real, *args)] if after else []), SIGINT)

    monkeypatch.setattr(LIB, name, fake)


@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("kind", CLOSES)
def test_an_interrupted_close_frees_once(monkeypatch, freed, kind, after):
    make, free, use = CLOSES[kind]
    obj = make()
    owned = [obj, obj._program] if kind == "BatchProgram" else [obj]
    _interrupt(monkeypatch, free, after=after)
    with pytest.raises(KeyboardInterrupt):
        obj.close()
    with pytest.raises(ExecError, match="closed"):
        use(obj)
    obj.close()
    obj.__del__()
    assert all(o._closed for o in owned)
    del obj, owned
    gc.collect()
    assert len(freed[free]) == after  # interrupted before it, the object leaks
    for addresses in freed.values():
        assert len(addresses) == len(set(addresses))
    if kind == "BatchProgram":
        assert len(freed["wirelog_program_free"]) == 1


@pytest.mark.own_process  # leaks up to 2 GB, see tests/conftest.py
@pytest.mark.parametrize("kind", CLOSES)
def test_close_frees_at_most_once_when_interrupted_at_any_bytecode(reports, freed, kind):
    make, free, _ = CLOSES[kind]
    package = str(Path(io_adapter.__file__).parent)

    def interrupt_at(position: int, function: Callable[[], Any]) -> bool:
        seen = 0

        def trace(frame: Any, event: str, _arg: Any) -> Any:
            nonlocal seen
            if not frame.f_code.co_filename.startswith(package):
                return None
            frame.f_trace_opcodes = True
            if event == "opcode":
                seen += 1
                if seen == position:
                    raise KeyboardInterrupt
            return trace

        before = sys.gettrace()
        sys.settrace(trace)
        try:
            function()
        except KeyboardInterrupt:
            pass
        finally:
            sys.settrace(before)
        return seen >= position

    position = 1
    while True:
        obj = make()
        freed[free].clear()
        interrupted_here = interrupt_at(position, obj.close)
        obj.close()
        del obj
        gc.collect()
        assert len(freed[free]) <= 1
        if not interrupted_here:
            break
        position += 1
    assert len(freed[free]) == 1


@pytest.mark.parametrize("kind", CLOSES)
@pytest.mark.parametrize("copied", [copy.deepcopy, pickle.dumps])
def test_a_wirelog_object_cannot_be_copied(freed, kind, copied):
    """A copy would own, and free, the same wirelog object."""
    make, free, _ = CLOSES[kind]
    with make() as obj:
        with pytest.raises(ValueError, match="cannot be copied or pickled"):
            copied(obj)
        gc.collect()
        assert freed[free] == []
    assert len(freed[free]) == 1


@pytest.mark.parametrize(
    "use",
    [
        BatchProgram.optimize,
        BatchProgram.evaluate,
        BatchProgram.load_all_facts,
        BatchProgram.load_input_files,
        BatchProgram.optimizer_debug,
        lambda b: b.load_facts_from_csv("n", "unused.csv"),
    ],
)
@pytest.mark.parametrize("make", [_loaded, partial(BatchProgram.from_string, FACTS)])
def test_a_batch_program_refuses_a_closed_program(make, use):
    """With and without an executor, which points into the program."""
    with make() as batch:
        batch.program.close()
        with pytest.raises(ExecError, match="Program is closed"):
            use(batch)


@pytest.mark.parametrize("kind", ["EasySession", "Session"])
def test_a_second_close_waits_for_the_first(monkeypatch, kind):
    """Otherwise its caller could free the program while wirelog still uses it."""
    make, free, _ = CLOSES[kind]
    session = make()
    real = getattr(LIB, free)
    order: list[str] = []

    def close_again() -> None:
        session.close()
        order.append("second close returned")

    second = threading.Thread(target=close_again)

    def slow_free(handle: Any) -> None:
        second.start()
        second.join(0.2)  # only a wrong close() returns within this time
        real(handle)
        order.append("freed")

    monkeypatch.setattr(LIB, free, slow_free)
    session.close()
    second.join(10)
    assert order == ["freed", "second close returned"]


@pytest.mark.parametrize("kind", ["EasySession", "Session"])
def test_a_closed_session_needs_no_lock(kind):
    """`__del__` must not wait for a lock that another thread holds."""
    session = CLOSES[kind][0]()
    session.close()
    with session._lock:
        thread = threading.Thread(target=session.close, daemon=True)
        thread.start()
        thread.join(10)
        assert not thread.is_alive()


CREATES = {
    "from_string": (
        lambda: partial(Program.from_string, SRC),
        "wirelog_parse_string",
        "wirelog_program_free",
    ),
    "EasySession": (
        lambda: partial(EasySession, SRC),
        "wirelog_easy_open_opts",
        "wirelog_easy_close",
    ),
    "Session": (
        lambda: partial(Session, Program.from_string(SRC)),
        "wirelog_session_create",
        "wirelog_session_destroy",
    ),
    "executor": (
        lambda: BatchProgram.from_string(SRC).load_all_facts,
        "wirelog_executor_create",
        "wirelog_executor_free",
    ),
    "evaluate": (lambda: _loaded().evaluate, "wirelog_evaluate", "wirelog_result_free"),
}


@pytest.mark.parametrize("kind", CREATES)
def test_an_object_created_before_an_interrupt_is_freed(monkeypatch, freed, kind):
    prepare, create, free = CREATES[kind]
    action = prepare()
    _interrupt(monkeypatch, create, after=True)
    with pytest.raises(KeyboardInterrupt):
        action()
    del action
    gc.collect()
    assert len(freed[free]) == 1


def test_every_create_function_returns_an_owner():
    """`wirelog_parse_with_error_info` is a stub in wirelog, so it has no case above."""
    for name in (
        "wirelog_parse",
        "wirelog_parse_string",
        "wirelog_parse_with_error_info",
        "wirelog_executor_create",
        "wirelog_evaluate",
    ):
        assert issubclass(getattr(LIB, name).restype, OwnedHandle), name


@pytest.mark.parametrize("created", [True, False])
def test_no_session_outlives_its_program_after_an_interrupt(monkeypatch, created):
    """The interrupt comes after the C call, or while the constructor does the rest."""
    order: list[str] = []
    for name in ("wirelog_session_destroy", "wirelog_program_free"):
        real = getattr(LIB, name)
        monkeypatch.setattr(
            LIB, name, lambda h, real=real, name=name: (order.append(name), real(h))
        )
    if created:
        _interrupt(monkeypatch, "wirelog_session_create", after=True)
    else:
        monkeypatch.setattr(session_module, "InternTable", lambda _fn, **_kw: _in_c(SIGINT))
    with pytest.raises(KeyboardInterrupt):
        with Program.from_string(SRC) as program:
            Session(program)
    assert order == ["wirelog_session_destroy"] * created + ["wirelog_program_free"]


SCHEME = "interrupted"


class _Rows:
    def read(self, _ctx: Any) -> Any:
        return [[1]]


def _pointed_to() -> int | None:
    found = LIB.wirelog_io_find_adapter(SCHEME.encode())
    return ctypes.addressof(found.contents) if found else None


def _kept() -> list[int]:
    return [ctypes.addressof(r.adapter_struct) for r in io_adapter._REGISTRY.values()]


@pytest.fixture
def scheme() -> Iterator[None]:
    yield
    LIB.wirelog_io_unregister_adapter(SCHEME.encode())


@pytest.mark.parametrize("after", [False, True])
def test_an_interrupted_registration_is_all_or_nothing(monkeypatch, scheme, after):
    _interrupt(monkeypatch, "wirelog_io_register_adapter", after=after)
    with pytest.raises(KeyboardInterrupt):
        io_adapter.register_adapter(SCHEME)(_Rows)
    gc.collect()
    assert (SCHEME in io_adapter.registered_schemes()) == after
    assert _kept() == ([_pointed_to()] if after else [])
    io_adapter.unregister_adapter(SCHEME)
    assert _pointed_to() is None
    io_adapter.register_adapter(SCHEME)(_Rows)
    with BatchProgram.from_string(ADAPTER_SRC) as program:
        assert program.evaluate().relation("o") == [(1,)]
    io_adapter.unregister_adapter(SCHEME)
    assert _kept() == []


@pytest.mark.parametrize("after", [False, True])
def test_an_interrupted_unregistration_is_all_or_nothing(monkeypatch, scheme, after):
    io_adapter.register_adapter(SCHEME)(_Rows)
    _interrupt(monkeypatch, "wirelog_io_unregister_adapter", after=after)
    with pytest.raises(KeyboardInterrupt):
        io_adapter.unregister_adapter(SCHEME)
    assert (SCHEME in io_adapter.registered_schemes()) != after
    assert _kept() == ([] if after else [_pointed_to()])
    io_adapter.unregister_adapter(SCHEME)
    io_adapter.register_adapter(SCHEME)(_Rows)
    io_adapter.unregister_adapter(SCHEME)
    assert _pointed_to() is None
    assert _kept() == []


@pytest.mark.parametrize("interrupt", [False, True])
def test_a_refused_duplicate_leaves_the_adapter_alone(monkeypatch, scheme, interrupt):
    io_adapter.register_adapter(SCHEME)(_Rows)
    before = _pointed_to()
    if interrupt:
        _interrupt(monkeypatch, "wirelog_io_register_adapter", after=True)
    with pytest.raises(KeyboardInterrupt if interrupt else WirelogIOError):
        io_adapter.register_adapter(SCHEME)(_Rows)
    gc.collect()
    assert _pointed_to() == before
    assert _kept() == [before]
    with BatchProgram.from_string(ADAPTER_SRC) as program:
        assert program.evaluate().relation("o") == [(1,)]
    io_adapter.unregister_adapter(SCHEME)


def test_an_adapter_that_wirelog_cannot_find_is_kept():
    """wirelog cuts the name, so the pointer cannot be checked or removed."""
    name = "x" * 64
    io_adapter.register_adapter(name)(_Rows)
    try:
        assert name in io_adapter.registered_schemes()
        with pytest.raises(WirelogIOError, match="not found"):
            io_adapter.unregister_adapter(name)
        assert name in io_adapter.registered_schemes()
    finally:
        assert LIB.wirelog_io_unregister_adapter(b"x" * 63) == 0
        for key, registration in list(io_adapter._REGISTRY.items()):
            if registration.scheme == name:
                del io_adapter._REGISTRY[key]


def test_a_refused_adapter_is_dropped_even_if_wirelog_cannot_find_it(monkeypatch):
    name = "x" * 64
    monkeypatch.setattr(LIB, "wirelog_io_register_adapter", lambda _adapter: -1)
    with pytest.raises(WirelogIOError):
        io_adapter.register_adapter(name)(_Rows)
    assert name not in io_adapter.registered_schemes()
    assert _kept() == []


# --- freeing a program after the objects that borrow it (#238) -------------

USER_FREES = ("wirelog_session_destroy", "wirelog_executor_free", "wirelog_result_free")


@pytest.fixture
def free_order(monkeypatch) -> list[str]:
    """The wirelog free functions that the next calls run, in order."""
    names: list[str] = []
    for name in (*USER_FREES, "wirelog_program_free"):
        real = getattr(LIB, name)

        def record_free(handle: Any, real: Any = real, name: str = name) -> None:
            if handle.value:
                names.append(name)
            real(handle)

        monkeypatch.setattr(LIB, name, record_free)
    return names


def _program_last(names: list[str]) -> bool:
    """Whether no session, executor or result was freed after the program."""
    return "wirelog_program_free" not in names[:-1]


# make an object that borrows its program, the function that frees the object
BORROWERS: dict[str, tuple[Callable[[], Any], str]] = {
    "Session": (lambda: Session(Program.from_string(SRC)), "wirelog_session_destroy"),
    "BatchProgram": (_loaded, "wirelog_executor_free"),
}


def _owners(obj: Any) -> list[weakref.ref[Any]]:
    user = obj._owned if isinstance(obj, Session) else obj._executor
    return [weakref.ref(user), weakref.ref(obj._program._owned)]


def _interrupt_at(
    position: int, function: Callable[[], Any], *, owners_may_leak: bool = True
) -> tuple[bool, bool]:
    """`_signal_at`, also when the signal is still pending as `function` ends.

    Returns whether the bytecode exists, and whether the signal may have left
    the program allocated. That is so when `record_free` took it: it is Python
    code, so it then never calls the C function. And when the owners in
    `_owned.py` took it: they leak rather than free in the wrong order, and
    the garbage collector runs each finalizer only once.
    """
    package = str(Path(io_adapter.__file__).parent)
    install = signal.signal
    places: list[str] = []

    def install_noting_place(number: int, handler: Any) -> Any:
        def noting_place(signum: int, frame: Any) -> None:
            # Skip the frames of tracers, such as `_signal_at` or coverage.
            place = frame
            while place is not None and not (
                place.f_code.co_filename.startswith(package)
                or place.f_code.co_name == "record_free"
            ):
                place = place.f_back
            if place is not None:
                places.append(f"{Path(place.f_code.co_filename).name}:{place.f_code.co_name}")
            handler(signum, frame)

        return install(number, noting_place)

    signal.signal = install_noting_place  # type: ignore[assignment]
    try:
        found = _signal_at(position, function)
    except KeyboardInterrupt:
        found = True
    finally:
        signal.signal = install
    return found, any(
        (owners_may_leak and p.startswith("_owned.py:")) or p.endswith(":record_free")
        for p in places
    )


@pytest.mark.parametrize("program_first", [True, False])
@pytest.mark.parametrize("kind", BORROWERS)
def test_the_program_is_freed_last_in_any_finalizer_order(free_order, kind, program_first):
    """The garbage collector finalizes a reference cycle in any order."""
    make, user = BORROWERS[kind]
    obj = make()
    first, second = (obj.program, obj) if program_first else (obj, obj.program)
    first.__del__()
    second.__del__()
    assert free_order == [user, "wirelog_program_free"]


@pytest.mark.parametrize("kind", BORROWERS)
def test_a_cycle_frees_the_program_last(free_order, kind):
    make, user = BORROWERS[kind]
    obj = make()
    obj.me = obj.program.me = obj
    del obj
    gc.collect()
    assert free_order == [user, "wirelog_program_free"]


@pytest.mark.parametrize("kind", BORROWERS)
def test_an_interrupted_del_frees_the_program_last(reports, free_order, kind):
    make, user = BORROWERS[kind]
    refs = [make()]
    _in_c(SIGINT, refs.clear)
    gc.collect()
    assert reports == ["KeyboardInterrupt"]
    assert free_order == [user, "wirelog_program_free"]


@pytest.mark.parametrize("kind", BORROWERS)
def test_a_program_closed_first_is_freed_with_its_last_user(free_order, kind):
    make, user = BORROWERS[kind]
    obj = make()
    obj.program.close()
    assert free_order == []
    with pytest.raises(ExecError, match="Program is closed"):
        CLOSES[kind][2](obj)
    obj.close()
    assert free_order == [user, "wirelog_program_free"]


def test_a_closed_program_lends_to_no_one():
    program = Program.from_string(SRC)
    owner = program._owned
    program.close()
    with pytest.raises(ExecError, match="Program is closed"):
        Session(program)
    assert not owner.lend(OwnedSession())
    assert owner._users == 0


@pytest.mark.own_process  # leaks up to 2 GB, see tests/conftest.py
@pytest.mark.parametrize("kind", BORROWERS)
def test_the_program_is_freed_last_when_creation_is_interrupted(reports, free_order, kind):
    """Also when the object is closed while the traceback still holds a local."""
    _interrupt_at(10**9, Program.from_string(SRC).close)  # 3.12 traces no bytecode of a first run
    position = 0
    found = True
    while found:
        position += 1
        free_order.clear()
        program = Program.from_string(SRC)
        made: list[Any] = []

        def create() -> None:
            try:
                if kind == "Session":
                    made.append(Session(program))
                else:
                    made.append(BatchProgram(program))
                    made[0].load_all_facts()
            finally:
                for obj in made:
                    obj.close()
                program.close()

        found, may_leak = _interrupt_at(position, create)
        owner = weakref.ref(program._owned)
        del program, made
        gc.collect()
        assert _program_last(free_order), f"{free_order} at bytecode {position}"
        assert may_leak or "wirelog_program_free" in free_order, f"at bytecode {position}"
        # A tracer such as coverage can keep a frame, and the owner, alive.
        assert getattr(owner(), "value", None) is None, f"not freed at bytecode {position}"
    assert position > 10


@pytest.mark.own_process  # leaks up to 2 GB, see tests/conftest.py
@pytest.mark.parametrize("closed_first", [False, True])
@pytest.mark.parametrize("kind", BORROWERS)
def test_the_program_is_freed_last_when_del_is_interrupted(reports, free_order, kind, closed_first):
    make, _user = BORROWERS[kind]
    _interrupt_at(10**9, Program.from_string(SRC).close)
    position = 0
    found = True
    while found:
        position += 1
        free_order.clear()
        refs = [make()]
        owners = _owners(refs[0])
        if closed_first:
            refs[0].program.close()
        found, may_leak = _interrupt_at(position, refs.clear)
        gc.collect()
        assert _program_last(free_order), f"{free_order} at bytecode {position}"
        assert may_leak or free_order[-1:] == ["wirelog_program_free"], position
        assert not [o for o in owners if o() is not None], f"left alive at bytecode {position}"
    assert position > 10


@pytest.mark.own_process  # leaks up to 2 GB, see tests/conftest.py
@pytest.mark.parametrize("kind", BORROWERS)
def test_the_program_is_freed_last_when_a_cycle_is_interrupted(reports, free_order, kind):
    make, _user = BORROWERS[kind]
    _interrupt_at(10**9, Program.from_string(SRC).close)
    position = 0
    found = True
    while found:
        position += 1
        free_order.clear()
        obj = make()
        owners = _owners(obj)
        obj.me = obj.program.me = obj
        del obj
        found, may_leak = _interrupt_at(position, gc.collect)
        gc.collect()
        assert _program_last(free_order), f"{free_order} at bytecode {position}"
        assert may_leak or free_order[-1:] == ["wirelog_program_free"], position
        assert not [o for o in owners if o() is not None], f"left alive at bytecode {position}"
    assert position > 10


def test_closing_the_program_races_creating_a_session(free_order):
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        for _ in range(200):
            program = Program.from_string(SRC)
            made: list[Any] = []
            start = threading.Barrier(2)

            def create() -> None:
                start.wait()
                try:
                    made.append(Session(program))
                except ExecError:
                    pass

            thread = threading.Thread(target=create)
            thread.start()
            start.wait()
            program.close()
            thread.join()
            for session in made:
                session.close()
            assert program._owned.value is None and program._owned._users == 0
            assert _program_last(free_order), free_order
            free_order.clear()
    finally:
        sys.setswitchinterval(interval)


# --- a result borrows the program too (#245) --------------------------------


def _batch_and_result() -> list[Any]:
    batch = _loaded()
    return [batch, batch.evaluate()]


def _result_owners(objs: list[Any]) -> list[weakref.ref[Any]]:
    batch, result = objs
    return [weakref.ref(o) for o in (batch._executor, result._owned, batch.program._owned)]


@pytest.mark.parametrize("order", ["batch, result", "result, batch", "program, result, batch"])
def test_a_result_and_its_batch_free_the_program_last_in_any_finalizer_order(free_order, order):
    batch, result = _batch_and_result()
    objs = {"batch": batch, "result": result, "program": batch.program}
    for name in order.split(", "):
        objs[name].__del__()
    assert _program_last(free_order), free_order
    assert sorted(free_order) == sorted(
        ["wirelog_executor_free", "wirelog_result_free", "wirelog_program_free"]
    )


def test_a_cycle_through_a_result_frees_the_program_last(free_order):
    batch, result = _batch_and_result()
    result.me = batch.me = batch.program.me = (batch, result)
    del batch, result
    gc.collect()
    assert _program_last(free_order), free_order
    assert "wirelog_program_free" in free_order


def _closed_batch_and_result() -> list[Any]:
    """A result that alone holds its program, as its batch is closed.

    The interrupt tests below are about the result. An interrupt in the free
    of an executor leaks it, and an evaluated executor reserves about 128 MB.
    Leaving the executor in reach of the interrupt mostly adds such leaks, on
    the executor path that `test_the_program_is_freed_last_when_del_is_interrupted`
    covers, and enough of them exhaust the commit limit of a Windows runner,
    which fails the later tests. What this gives up is an interrupt while two
    borrowers hold the program; the finalizer order tests above cover that
    case without one.
    """
    batch, _ = objs = _batch_and_result()
    batch.close()
    return objs


def test_the_program_is_freed_last_when_del_of_a_result_is_interrupted(reports, free_order):
    _interrupt_at(10**9, Program.from_string(SRC).close)
    position = 0
    found = True
    while found:
        position += 1
        free_order.clear()
        refs = _closed_batch_and_result()
        owners = _result_owners(refs)
        found, may_leak = _interrupt_at(position, refs.clear)
        gc.collect()
        assert _program_last(free_order), f"{free_order} at bytecode {position}"
        assert may_leak or free_order[-1:] == ["wirelog_program_free"], position
        assert not [o for o in owners if o() is not None], f"left alive at bytecode {position}"
    assert position > 10


def test_the_program_is_freed_last_when_a_cycle_through_a_result_is_interrupted(
    reports, free_order
):
    _interrupt_at(10**9, Program.from_string(SRC).close)
    position = 0
    found = True
    while found:
        position += 1
        free_order.clear()
        objs = _closed_batch_and_result()
        owners = _result_owners(objs)
        objs[1].me = objs[0].program.me = objs
        del objs
        found, may_leak = _interrupt_at(position, gc.collect)
        gc.collect()
        assert _program_last(free_order), f"{free_order} at bytecode {position}"
        assert may_leak or free_order[-1:] == ["wirelog_program_free"], position
        assert not [o for o in owners if o() is not None], f"left alive at bytecode {position}"
    assert position > 10


# make an object that borrows its program, without a lock of its own (#242)
UNLOCKED: dict[str, tuple[Callable[[Program], Any], str]] = {
    "BatchProgram": (lambda p: _loaded_from(p), "wirelog_executor_free"),
    "Session(lock=False)": (lambda p: Session(p, lock=False), "wirelog_session_destroy"),
}


def _loaded_from(program: Program) -> BatchProgram:
    batch = BatchProgram(program)
    batch.load_all_facts()
    return batch


@pytest.mark.parametrize("kind", UNLOCKED)
def test_a_second_free_waits_for_the_c_call_of_the_first(monkeypatch, free_order, kind):
    """Otherwise the second ends the borrow, and frees the program, under wirelog."""
    make, user = UNLOCKED[kind]
    program = Program.from_string(SRC)
    obj = make(program)
    real = getattr(LIB, user)
    entered, leave = threading.Event(), threading.Event()

    def held_free(handle: Any) -> None:
        free_order.append(f"{user} start")
        entered.set()
        leave.wait(10)
        real(handle)

    monkeypatch.setattr(LIB, user, held_free)
    first = threading.Thread(target=obj.close)
    first.start()
    assert entered.wait(10)

    def close_both() -> None:
        obj.close()
        program.close()

    borrower = obj._executor if isinstance(obj, BatchProgram) else obj._owned
    lock, waiting = borrower._freeing, threading.Event()

    class NotedLock:
        """The lock, noting that the second thread is about to wait for it."""

        def __enter__(self) -> None:
            waiting.set()
            lock.__enter__()

        def __exit__(self, *exc: object) -> None:
            lock.__exit__(*exc)

    borrower._freeing = NotedLock()
    second = threading.Thread(target=close_both)
    second.start()
    assert waiting.wait(10), "the second close() did not wait for the lock"
    second.join(0.2)  # it is blocked on the lock now, unless free() is wrong
    waited = second.is_alive()
    leave.set()
    first.join(10)
    second.join(10)
    assert waited
    assert free_order == [f"{user} start", user, "wirelog_program_free"]


def _free_from_another_thread(borrower: Any) -> bool:
    """Whether another thread can take the lock of `borrower`, if it has one."""
    lock = borrower._freeing
    if lock is None:
        return True
    taken: list[bool] = []

    def take() -> None:
        taken.append(lock.acquire(timeout=5))
        if taken[0]:
            lock.release()

    thread = threading.Thread(target=take)
    thread.start()
    thread.join()
    return taken == [True]


@pytest.mark.own_process  # leaks up to 2 GB, see tests/conftest.py
@pytest.mark.parametrize("then", ["close", "gc"])
@pytest.mark.parametrize("kind", UNLOCKED)
def test_an_interrupted_free_leaves_the_program_freeable(reports, free_order, kind, then):
    """A signal at any bytecode of `close()` leaves the borrow to the next free."""
    make, user = UNLOCKED[kind]
    _interrupt_at(10**9, Program.from_string(SRC).close)
    position = 0
    found = True
    while found:
        position += 1
        program = Program.from_string(SRC)
        obj = make(program)
        program.close()  # so that ending the borrow frees the program
        free_order.clear()
        borrower = obj._executor if isinstance(obj, BatchProgram) else obj._owned
        found, may_leak = _interrupt_at(position, obj.close, owners_may_leak=False)
        # The same thread would get a reentrant lock again: try another one.
        assert _free_from_another_thread(borrower), f"lock left held at bytecode {position}"
        owner = weakref.ref(program._owned)
        if then == "close":
            obj.close()
            program.close()
        del obj, program
        gc.collect()
        assert _program_last(free_order), f"{free_order} at bytecode {position}"
        assert may_leak or free_order.count("wirelog_program_free") == 1, position
        assert getattr(owner(), "value", None) is None, f"not freed at bytecode {position}"
    assert position > 10


@pytest.mark.parametrize("then", ["close", "gc"])
@pytest.mark.parametrize("kind", UNLOCKED)
def test_a_free_interrupted_after_the_c_call_leaves_the_program_freeable(
    monkeypatch, free_order, kind, then
):
    """The borrow outlives a raise between the C free and its end.

    The sweep above cannot check this place, because the signal is handled in
    the recording wrapper there and may leak. Ending the borrow before the C
    call instead would leave the program allocated for good.
    """
    make, user = UNLOCKED[kind]
    program = Program.from_string(SRC)
    obj = make(program)
    program.close()  # so that ending the borrow frees the program
    _interrupt(monkeypatch, user, after=True)
    try:
        obj.close()
    except KeyboardInterrupt:
        pass
    else:
        pytest.fail("the signal was not raised")
    assert free_order == [user]
    if then == "close":
        obj.close()
    del obj, program
    gc.collect()
    assert free_order == [user, "wirelog_program_free"]


@pytest.mark.parametrize("kind", UNLOCKED)
def test_a_signal_handler_may_free_the_object_again(monkeypatch, free_order, kind):
    """The lock is reentrant: a handler on the freeing thread does not wait for it."""
    make, user = UNLOCKED[kind]
    program = Program.from_string(SRC)
    obj = make(program)

    borrower = obj._executor if isinstance(obj, BatchProgram) else obj._owned
    reentered: list[bool] = []

    def close_both(_signum: int, _frame: Any) -> None:
        # A lock that is not reentrant would hang `close()`: fail instead.
        reentered.append(borrower._freeing.acquire(timeout=5))
        if reentered[0]:
            borrower._freeing.release()
            obj.close()
            program.close()

    before = signal.signal(signal.SIGINT, close_both)
    try:
        _interrupt(monkeypatch, user, after=True)
        obj.close()
    finally:
        signal.signal(signal.SIGINT, before)
    assert reentered == [True]
    assert free_order == [user, "wirelog_program_free"]
