# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Bidirectional `str` ↔ wirelog intern-id cache.

wirelog represents every `STRING` column value as an `int64` id assigned
by an intern table. Forward interning (str → id) is exposed via
`wirelog_easy_intern`; reverse interning (id → str) is exposed via
`wirelog_easy_symbol_text` / `wirelog_session_symbol_text` (wirelog >=
0.74.0). PyreWire maintains a local `id ↔ str` cache populated on
forward calls and `remember()`, and falls back to `reverse_fn` on a
cache miss when supplied.
"""

from __future__ import annotations

from collections.abc import Callable

from .errors import WirelogInternError
from .locks import SignalSafeRLock


class InternTable:
    """Bidirectional id ↔ string cache, backed by a wirelog intern call."""

    def __init__(
        self,
        intern_fn: Callable[[bytes], int],
        *,
        reverse_fn: Callable[[int], str | None] | None = None,
    ) -> None:
        """`intern_fn(bytes) -> int` must return the id wirelog assigned,
        or a negative number on error. Optional `reverse_fn(id) -> str | None`
        resolves ids not yet in the local cache."""
        self._intern_fn = intern_fn
        self._reverse_fn = reverse_fn
        self._forward: dict[str, int] = {}
        self._reverse: dict[int, str] = {}
        self._lock = SignalSafeRLock()

    def intern(self, value: str) -> int:
        """Return the id for `value`, calling wirelog at most once per
        distinct string. Raises `WirelogInternError` if the underlying
        intern call signals failure (return < 0)."""
        # No lock for a known string: one dict lookup is atomic.
        cached = self._forward.get(value)
        if cached is not None:
            return cached
        with self._lock:
            cached = self._forward.get(value)
            if cached is not None:
                return cached
            rc = int(self._intern_fn(value.encode("utf-8")))
            if rc < 0:
                raise WirelogInternError(f"wirelog intern failed for {value!r} (rc={rc})")
            self._reverse[rc] = value  # first, so a cached id can be decoded
            self._forward[value] = rc
            return rc

    def lookup(self, sym_id: int) -> str:
        """Reverse intern. Checks the local cache first, then `reverse_fn`
        if configured. Raises `WirelogInternError` if `sym_id` cannot be
        resolved."""
        sid = int(sym_id)
        # No lock for a known id: one dict lookup is atomic.
        cached = self._reverse.get(sid)
        if cached is not None:
            return cached
        if self._reverse_fn is not None:
            text = self._reverse_fn(sid)
            if text is not None:
                with self._lock:
                    self._reverse[sid] = text
                return text
        raise WirelogInternError(
            f"intern id {sym_id} could not be resolved; "
            "call intern() with the matching string or remember() with the (id, str) pair."
        )

    def remember(self, sym_id: int, value: str) -> None:
        """Insert an externally-observed (id, value) pair into the cache."""
        with self._lock:
            sid = int(sym_id)
            self._reverse[sid] = value
            self._forward[value] = sid

    def size(self) -> int:
        """Number of distinct (id, value) pairs cached."""
        with self._lock:
            return len(self._forward)

    def contains_id(self, sym_id: int) -> bool:
        with self._lock:
            return int(sym_id) in self._reverse

    def contains_value(self, value: str) -> bool:
        with self._lock:
            return value in self._forward


__all__ = ["InternTable"]
