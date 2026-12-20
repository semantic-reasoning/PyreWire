# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Recover an exception that escapes a ctypes callback.

Python runs signal handlers between bytecodes. A signal that arrives while C
code runs is handled at the first instruction of the next callback, before any
`try` in it. ctypes then gives the exception to `sys.unraisablehook` and
returns an undefined value to C. `call_c` collects it there and raises it.
"""

from __future__ import annotations

import sys
import threading
import traceback
from collections.abc import Callable
from types import CodeType, FrameType
from typing import Any, TypeVar

_F = TypeVar("_F", bound=Callable[..., Any])

_CALLBACK_CODE: set[CodeType] = set()


def c_callback(fn: _F) -> _F:
    """Mark `fn` as the body of a ctypes callback that `call_c` watches."""
    _CALLBACK_CODE.add(fn.__code__)
    return fn


class _Escapes(list[Any]):
    """The `sys.unraisablehook` of one C call: keeps every report.

    Calling it runs no bytecode. In a hook written in Python, a second pending
    signal would be handled at its first instruction and lose both exceptions.
    """

    __slots__ = ("previous", "checked", "interrupted")
    previous: Callable[[Any], object] | None
    checked: int
    interrupted: bool
    __call__ = list.append


class _Retired(_Escapes):
    """An `_Escapes` after its call, in case other code saved the hook."""

    __slots__ = ()

    def __call__(self, report: Any) -> None:
        _pass_on(self, report)


def _pass_on(hook: _Escapes, report: Any) -> None:
    """Give `report` to the hook that was installed before `hook`."""
    previous = sys.__unraisablehook__ if hook.previous is None else hook.previous
    try:
        previous(report)
    except (Exception, SystemExit):  # Python also falls back when a hook fails
        sys.__unraisablehook__(report)


def _callback_frame(report: Any) -> FrameType | None:
    """Return the frame of the marked callback that `report` left, if any."""
    tb = report.exc_traceback
    if tb is None or tb.tb_frame.f_code not in _CALLBACK_CODE:
        return None
    frame: FrameType = tb.tb_frame
    return frame


def _runs_below(frame: FrameType | None, caller: FrameType) -> bool:
    """Whether `caller` is the innermost `call_c` frame on the stack of `frame`.

    The hook sees every thread, and a nested call passes its reports on. Such
    a report belongs to another call, or to none.
    """
    while frame is not None:
        if frame.f_code is call_c.__code__:
            return frame is caller
        frame = frame.f_back
    return False


def _on_main_thread() -> bool:
    # Python runs signal handlers on this thread only.
    return threading.get_ident() == threading.main_thread().ident


def interrupted() -> bool:
    """Whether an exception already escaped a callback of the running C call.

    Only for a marked callback, which must not run user code then.
    """
    hook = sys.unraisablehook
    if type(hook) is not _Escapes or not hook or not _on_main_thread():
        return False
    if not hook.interrupted:
        caller = sys._getframe(1).f_back
        start, end = hook.checked, len(hook)
        for report in hook[start:end]:
            frame = _callback_frame(report)
            if frame is not None and frame.f_back is caller:
                hook.interrupted = True
        hook.checked = end
    return hook.interrupted


def more_urgent(first: BaseException | None, second: BaseException) -> BaseException:
    """Return the exception to raise when only one of two can be.

    A request to stop, such as `KeyboardInterrupt`, wins over an `Exception`.
    Otherwise the first one wins.
    """
    if first is None or (isinstance(first, Exception) and not isinstance(second, Exception)):
        return second
    return first


def _note(chosen: BaseException, ignored: BaseException) -> None:
    """Name `ignored` in the traceback of `chosen`.

    Not through `__context__`, which `raise` replaces while another exception
    is being handled.
    """
    try:
        text = "".join(traceback.format_exception_only(ignored)).strip()
        chosen.add_note(f"Another exception was raised in the same wirelog call: {text}")
    except Exception:  # such as a frozen dataclass, which refuses a note
        pass


def _choose(
    hook: _Escapes,
    caller: FrameType,
    raised: BaseException | None,
    stored: Callable[[], BaseException | None] | None,
) -> BaseException | None:
    """Return the exception that `call_c` must raise.

    The others stay visible: an escaped one goes to the previous hook, and the
    raised or stored one into a note on the returned exception.
    """
    ours = []
    for report in hook:
        if _runs_below(_callback_frame(report), caller):
            ours.append(report)
        else:
            _pass_on(hook, report)
    hook.clear()
    if not ours and raised is None:
        return None
    chosen = None
    for report in ours:
        chosen = more_urgent(chosen, report.exc_value)
    for other in (raised, stored() if stored is not None else None):
        if other is None:
            continue
        before, chosen = chosen, more_urgent(chosen, other)
        if before is not None and before is not other:
            _note(chosen, other if chosen is before else before)
    for report in ours:
        if report.exc_value is not chosen:
            _pass_on(hook, report)
    return chosen


def call_c(
    fn: Any,
    *args: Any,
    undo: Callable[[Any], object] | None = None,
    stored: Callable[[], BaseException | None] | None = None,
) -> Any:
    """Call the C function `fn`, which may run marked callbacks.

    Reports from other code, such as a failing `__del__`, reach the previous
    `sys.unraisablehook` after the call.

    Args:
        fn: The C function.
        *args: Its arguments.
        undo: Called with a true result that is not returned because an
            exception escaped a callback.
        stored: Takes the exception that a callback stored, if any. Called
            only when an exception escaped, so that a stored request to stop
            can be raised instead.

    Raises:
        BaseException: the exception that escaped a callback. When there are
            several, the first request to stop, such as `KeyboardInterrupt`,
            or else the first one.
    """
    if not _on_main_thread():
        return fn(*args)
    hook = _Escapes()
    hook.checked = 0
    hook.interrupted = False
    previous = hook.previous = sys.unraisablehook
    result = raised = lost = None
    try:
        try:
            sys.unraisablehook = hook
            result = fn(*args)
        finally:  # only attribute stores, so no signal handler runs before them
            if sys.unraisablehook is hook:
                sys.unraisablehook = previous
            hook.__class__ = _Retired
    except BaseException as exc:
        raised = exc
    if raised is None and not hook:
        return result
    try:
        lost = _choose(hook, sys._getframe(), raised, stored)
        if lost is None:
            return result
        if undo is not None and result:
            undo(result)
        raise lost
    finally:
        del lost, raised  # their tracebacks refer to this frame


__all__ = ["c_callback", "call_c", "interrupted", "more_urgent"]
