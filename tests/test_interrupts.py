# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""A signal that arrives while wirelog's C code runs must not be lost (#230)."""

from __future__ import annotations

import threading
from typing import Any

from pyrewire import EasySession
from pyrewire._core import _libc, callbacks

SRC = ".decl n(a: int64)\n.decl o(a: int64)\no(X) :- n(X).\n"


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
