# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Session-local compound handles (#23).

`wirelog_session_make_compound` and `wirelog_easy_make_compound` return
an opaque `uint64_t` handle that is **only valid until the owning
session is destroyed**. PyreWire wraps that handle in `Compound` and
weakly references the session so:

- Closing the session invalidates every compound it produced.
- Reading `compound.handle` after invalidation raises `ValueError`.
- The Python wrapper does NOT extend the session's lifetime — that
  would defeat the purpose; compounds are cheap views, not co-owners.
"""

from __future__ import annotations

import weakref
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._core.lanes import INT64_MAX, LaneInput, encode_lane
from ._ffi._enums import ColumnType
from ._ffi._types import CompoundArgStruct

if TYPE_CHECKING:  # pragma: no cover
    pass


@dataclass(frozen=True)
class CompoundArg:
    """One argument of a compound.

    `value` is checked against its column type when the argument is sent
    to wirelog, by `to_struct` (which `make_compound` calls before wirelog
    sees anything), with the same rules as a typed row (#223):

    - INT64, STRING and the other signed integer types hold
      ``-2**63 .. 2**63 - 1``. For STRING, `value` is the intern id.
    - UINT32 and UINT64 hold ``0 .. 2**64 - 1``. From ``2**63`` up the
      value is sent as the same 64 bits in wirelog's signed field.
    - The narrower width of INT32, UINT32 and BOOL is not checked, by
      PyreWire or by wirelog: the compound keeps the 64-bit value as
      given.
    - FLOAT is refused: wirelog's `make_compound` has no float lane.
    - A float that names an exact integer (`3.0`) is accepted; any other
      float is refused rather than truncated.

    Attributes:
        type: The argument's column type.
        value: The argument's value: an int, or anything with
            `__index__`, or a float naming an exact integer.
    """

    type: ColumnType
    value: LaneInput

    def to_struct(self) -> CompoundArgStruct:
        """Encode the argument as a `wirelog_compound_arg_t`.

        Returns:
            The struct, with `value` as the signed 64-bit field holds it.

        Raises:
            ValueError: `type` is not a `ColumnType` or is FLOAT, or
                `value` does not fit in the 64-bit lane of its type, or is
                a float that does not name an exactly representable
                integer.
            TypeError: `value` is a `str` or `bytes`, or is neither
                integer-like nor float-like.
        """
        try:
            column_type = ColumnType(self.type)
        except ValueError:
            raise ValueError(f"{self.type!r} is not a valid column type") from None
        if column_type == ColumnType.FLOAT:
            raise ValueError(
                "a FLOAT compound argument is not supported: wirelog's make_compound "
                "has no float lane"
            )
        if isinstance(self.value, (str, bytes)):
            raise TypeError(
                f"a compound argument value must be an integer, not "
                f"{type(self.value).__name__} {self.value!r}; for a STRING argument "
                f"pass the intern id, from EasySession.intern or Session.seed_intern"
            )
        lane = encode_lane(self.value, column_type)
        signed = lane - (1 << 64) if lane > INT64_MAX else lane
        return CompoundArgStruct(type=int(column_type), value=signed)


class Compound:
    """Session-local compound handle."""

    __slots__ = (
        "_session_ref",
        "functor",
        "arity",
        "_handle",
        "_invalidated",
    )

    def __init__(self, session: Any, functor: str, arity: int, raw_handle: int) -> None:
        if int(raw_handle) == 0:
            raise ValueError(f"compound {functor}/{arity} got a NULL handle from wirelog")
        self._session_ref = weakref.ref(session)
        self.functor: str = functor
        self.arity: int = int(arity)
        self._handle: int = int(raw_handle)
        self._invalidated: bool = False

    @property
    def handle(self) -> int:
        """Return the raw `uint64_t` compound handle.

        Raises `ValueError` if the owning session has been closed (or
        garbage-collected), since wirelog's contract says the handle is
        only valid for the session's lifetime.
        """
        if self._invalidated:
            raise ValueError(
                f"compound {self.functor}/{self.arity} is invalid (explicitly invalidated)"
            )
        sess = self._session_ref()
        if sess is None or getattr(sess, "_closed", False):
            raise ValueError(
                f"compound {self.functor}/{self.arity} is invalid (session has been closed)"
            )
        return self._handle

    def invalidate(self) -> None:
        """Mark this compound as no-longer-usable. Idempotent."""
        self._invalidated = True

    def __repr__(self) -> str:
        state = "invalid" if self._invalidated else f"handle={self._handle:#x}"
        return f"Compound({self.functor}/{self.arity}, {state})"


__all__ = ["Compound", "CompoundArg"]
