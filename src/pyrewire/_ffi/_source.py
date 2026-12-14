# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Raw ctypes bindings for wirelog's host source visit calls (#205).

Covers the two entry points wirelog 0.73.0 adds
(`WIRELOG_SOURCE_QUERY_VERSION` 2, wirelog#2487):

- `wirelog_session_source_visit(session, relation, ncols, max_rows, visit,
  user_data, &visited, &complete) -> wirelog_source_query_status_t`
- `wirelog_easy_source_visit(s, relation, ncols, max_rows, visit,
  user_data, &visited, &complete) -> wirelog_source_query_status_t`

Both pass every host source row of `relation` -- the rows the host
inserted and has not removed, never rows derived by rules -- to `visit`
without evaluating. The return value is a `SourceQueryStatus`, not a
`wirelog_error_t`.

The loader floor still admits wirelog 0.52.0, so the symbols are
registered only when the loaded library exports them; callers check
`has_source_visit_api()` and raise `WirelogVersionError` otherwise.
"""

from __future__ import annotations

import ctypes
from typing import Any

from . import LIB
from ._types import EasySessionHandle, SessionHandle, SourceRowFn

SOURCE_VISIT_ENTRY_POINTS = (
    "wirelog_session_source_visit",
    "wirelog_easy_source_visit",
)


def has_source_visit_api() -> bool:
    """Whether the loaded libwirelog exports the source visit entry points.

    False on any engine older than 0.73.0.
    """
    return all(hasattr(LIB, name) for name in SOURCE_VISIT_ENTRY_POINTS)


def _visit_argtypes(handle_type: Any) -> list[Any]:
    return [
        handle_type,
        ctypes.c_char_p,  # const char *relation
        ctypes.c_uint32,  # uint32_t ncols
        ctypes.c_uint64,  # uint64_t max_rows
        SourceRowFn,  # wirelog_source_row_fn visit
        ctypes.c_void_p,  # void *user_data
        ctypes.POINTER(ctypes.c_uint64),  # uint64_t *out_visited
        ctypes.POINTER(ctypes.c_bool),  # bool *out_complete
    ]


def _register() -> None:
    # Guarded like `_advanced`'s typed row entry points: an unguarded
    # attribute access would raise AttributeError at import time on an
    # engine older than 0.73.0 and take the whole package down.
    if not has_source_visit_api():
        return
    LIB.wirelog_session_source_visit.restype = ctypes.c_int
    LIB.wirelog_session_source_visit.argtypes = _visit_argtypes(SessionHandle)
    LIB.wirelog_easy_source_visit.restype = ctypes.c_int
    LIB.wirelog_easy_source_visit.argtypes = _visit_argtypes(EasySessionHandle)


_register()
