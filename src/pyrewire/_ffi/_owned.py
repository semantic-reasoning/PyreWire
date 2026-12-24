# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Handles that own the wirelog object they point to.

These classes are used as the `restype` of wirelog's create functions, so the
object has an owner as soon as ctypes has the result. A signal handler that
raises right after the C call then drops the owner, and `__del__` frees the
object.

Free an owned object only with `free()`. Passing the handle to the C free
function directly would free the object twice.

wirelog requires a program to be freed after the sessions and executors that
use it, and PyreWire reads the schemas of a batch result from its program.
Their owners therefore borrow the `OwnedProgram`, and the program is
freed when it was dropped and the last borrower has freed its object. That
holds whatever order `close()`, `__del__` or the garbage collector run in,
and when two threads free the same borrower at once: a borrower has a lock,
so the second waits until the first has ended its C call. A raise in the
middle of the counting can leave the program allocated, never freed early,
and a raise inside a borrower's `free()` leaves the borrow for the next
`free()` to end.

The counting relies on the GIL: between a check and the stores that depend on
it there is no call, so no signal handler and no other thread runs in between.
"""

from __future__ import annotations

import ctypes
from typing import ClassVar, NoReturn, Self

from .._core.locks import SignalSafeRLock
from . import LIB


class OwnedHandle(ctypes.c_void_p):
    """A pointer that is freed exactly once, by `free()` or by `__del__`."""

    _free_name: ClassVar[str]
    # The program this object borrows. A class default, because ctypes makes
    # the objects that a C function returns without calling `__init__`.
    _needs: OwnedProgram | None = None
    # Lets one thread at a time free a borrower, from `OwnedProgram._add()`.
    # Without it, a second `free()` could end the borrow, and so free the
    # program, while the first is still in the C call.
    _freeing: SignalSafeRLock | None = None

    @classmethod
    def adopt(cls, handle: ctypes.c_void_p) -> Self:
        """Return an owner for `handle`, which is `handle` itself if it is one."""
        return handle if isinstance(handle, cls) else cls(handle.value)

    def free(self) -> None:
        """Free the object. Does nothing when it was freed before.

        When another thread is freeing the object, waits until it is done.
        """
        lock = self._freeing
        if lock is None:  # it never borrowed a program
            self._free()
        else:
            with lock:  # reentrant, for a signal handler that frees it again
                self._free()

    def _free(self) -> None:
        function = getattr(LIB, self._free_name)
        taken = ctypes.c_void_p()
        # The handle is cleared first, so nothing can free the object again.
        # CPython handles signals and switches threads after a call, not after
        # an attribute access: keep calls out of the lines before `function`.
        taken.value, self.value = self.value, None
        if taken:
            function(taken)
        program = self._needs
        if program is not None:  # after the C call, so the program outlives it
            program._release(self)

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        # ctypes would copy the address into a second owner.
        raise ValueError("a wirelog handle cannot be copied or pickled")

    def __del__(self) -> None:
        try:
            self.free()
        except Exception:  # such as a missing `LIB` at interpreter exit
            pass


class OwnedProgram(OwnedHandle):
    """A program, freed after the last session, executor or result that borrows it."""

    _free_name = "wirelog_program_free"
    _users = 0
    _dropped = False

    def lend(self, user: OwnedHandle) -> bool:
        """Let `user` borrow the program until `user.free()`.

        Args:
            user: The owner of a session, executor or result that will use
                the program.

        Returns:
            False, and nothing is borrowed, when the program was dropped before.
        """
        self._add(user)
        if self._dropped:  # checked after counting, so that it cannot be missed
            self._release(user)
            return False
        return True

    def _add(self, user: OwnedHandle) -> None:
        if user._freeing is None:  # only this thread knows `user` yet
            user._freeing = SignalSafeRLock()
        # Count first: if anything stops this half way, the program leaks
        # instead of being freed too early.
        self._users += 1
        user._needs = self

    def _release(self, user: OwnedHandle) -> None:
        if user._needs is not self:
            return
        user._needs = None  # first, for the same reason as in `_add()`
        self._users -= 1
        if not self._users and self._dropped:
            OwnedHandle.free(self)

    def free(self) -> None:
        """Free the program, or let the last borrower free it.

        Does nothing when it was freed before.
        """
        self._dropped = True
        if not self._users:
            OwnedHandle.free(self)


class OwnedExecutor(OwnedHandle):
    _free_name = "wirelog_executor_free"


class OwnedResult(OwnedHandle):
    _free_name = "wirelog_result_free"


class OwnedSession(OwnedHandle):
    _free_name = "wirelog_session_destroy"


class OwnedEasySession(OwnedHandle):
    _free_name = "wirelog_easy_close"
