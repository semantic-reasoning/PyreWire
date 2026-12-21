# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""A reentrant lock that an interrupted `with` does not leave held."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any


class SignalSafeRLock:
    """A `threading.RLock()` for `with` blocks that a signal handler may interrupt.

    On CPython 3.14, a handler that raises right after a plain
    `lock.__enter__()` skips `__exit__`, so the lock stays held
    (python/cpython#148874, fixed in 3.15). This class can go when no
    supported Python has that bug.

    It is not a subclass: gevent, eventlet and profilers replace
    `threading.RLock`, some of them after this module is imported, and the lock
    must be the one that they provide. If that one is written in Python, a
    signal can still leave it held.
    """

    # The lock's own methods, so that `~self` and `__exit__` run no bytecode here.
    __slots__ = ("__exit__", "__invert__", "acquire", "release")

    __exit__: Callable[..., None]
    __invert__: Any  # mypy does not accept a callable here
    acquire: Callable[..., bool]
    release: Callable[[], None]

    def __init__(self) -> None:
        lock: Any = threading.RLock()
        self.__exit__ = lock.__exit__
        self.__invert__ = self.acquire = lock.acquire
        self.release = lock.release

    def __enter__(self) -> bool:
        # CPython runs signal handlers after a call, but not after an operator
        # or a return from a Python function. `self.acquire()` here would
        # bring the bug back, on every Python version.
        return ~self  # type: ignore[no-any-return]
