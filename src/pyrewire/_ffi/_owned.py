# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Handles that own the wirelog object they point to.

These classes are used as the `restype` of wirelog's create functions, so the
object has an owner as soon as ctypes has the result. A signal handler that
raises right after the C call then drops the owner, and `__del__` frees the
object.

Free an owned object only with `free()`. Passing the handle to the C free
function directly would free the object twice.
"""

from __future__ import annotations

import ctypes
from typing import ClassVar, NoReturn, Self

from . import LIB


class OwnedHandle(ctypes.c_void_p):
    """A pointer that is freed exactly once, by `free()` or by `__del__`."""

    _free_name: ClassVar[str]

    @classmethod
    def adopt(cls, handle: ctypes.c_void_p) -> Self:
        """Return an owner for `handle`, which is `handle` itself if it is one."""
        return handle if isinstance(handle, cls) else cls(handle.value)

    def free(self) -> None:
        """Free the object. Does nothing when it was freed before."""
        function = getattr(LIB, self._free_name)
        taken = ctypes.c_void_p()
        # The handle is cleared first, so nothing can free the object again.
        # CPython handles signals and switches threads after a call, not after
        # an attribute access: keep calls out of the lines before `function`.
        taken.value, self.value = self.value, None
        if taken:
            function(taken)

    def __reduce_ex__(self, protocol: object) -> NoReturn:
        # ctypes would copy the address into a second owner.
        raise ValueError("a wirelog handle cannot be copied or pickled")

    def __del__(self) -> None:
        try:
            self.free()
        except Exception:  # such as a missing `LIB` at interpreter exit
            pass


class OwnedProgram(OwnedHandle):
    _free_name = "wirelog_program_free"


class OwnedExecutor(OwnedHandle):
    _free_name = "wirelog_executor_free"


class OwnedResult(OwnedHandle):
    _free_name = "wirelog_result_free"


class OwnedSession(OwnedHandle):
    _free_name = "wirelog_session_destroy"


class OwnedEasySession(OwnedHandle):
    _free_name = "wirelog_easy_close"
