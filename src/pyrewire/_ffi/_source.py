# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Raw ctypes bindings for wirelog's host source inspection calls.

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

It also covers the rest of the family, exported since wirelog 0.72.0
(`WIRELOG_SOURCE_QUERY_VERSION` 1, #208), on both session types:

- `*_source_count(s, relation, tuple, ncols, max_rows, &count)`
- `*_source_key_exists(s, relation, first_key, max_rows, &exists)`
- `*_source_validate(s, relation, expected_ncols)`
- `*_lookup_symbol(s, symbol, &id, &found)`

The loader floor, 0.74.0, has all of them. The loader cannot check an
engine that does not report its version, though: it only warns. So the
symbols are registered only when the loaded library exports them;
callers check `has_source_visit_api()` / `has_source_inspection_api()`
and raise `WirelogVersionError` otherwise.
"""

from __future__ import annotations

import ctypes
from typing import Any

from . import LIB
from ._types import EasySessionHandle, SessionHandle, SourceRowFn

# The first wirelog release that exports each family. Version errors and
# the docs test's skip messages read these, so they cannot drift apart.
SOURCE_VISIT_MIN_WIRELOG = "0.73.0"
SOURCE_INSPECTION_MIN_WIRELOG = "0.72.0"
SYMBOL_TEXT_MIN_WIRELOG = "0.74.0"

SOURCE_VISIT_ENTRY_POINTS = (
    "wirelog_session_source_visit",
    "wirelog_easy_source_visit",
)

SYMBOL_TEXT_ENTRY_POINTS = (
    "wirelog_session_symbol_text",
    "wirelog_easy_symbol_text",
)


SOURCE_INSPECTION_ENTRY_POINTS = (
    "wirelog_session_source_count",
    "wirelog_session_source_key_exists",
    "wirelog_session_source_validate",
    "wirelog_session_lookup_symbol",
    "wirelog_easy_source_count",
    "wirelog_easy_source_key_exists",
    "wirelog_easy_source_validate",
    "wirelog_easy_lookup_symbol",
)


def has_source_visit_api() -> bool:
    """Whether the loaded libwirelog exports the source visit entry points.

    False on any engine older than 0.73.0.
    """
    return all(hasattr(LIB, name) for name in SOURCE_VISIT_ENTRY_POINTS)


def has_source_inspection_api() -> bool:
    """Whether the loaded libwirelog exports count, key, validate and lookup.

    False on any engine older than 0.72.0.
    """
    return all(hasattr(LIB, name) for name in SOURCE_INSPECTION_ENTRY_POINTS)


def has_symbol_text_api() -> bool:
    """Whether the loaded libwirelog exports `*_symbol_text`.

    False on any engine older than 0.74.0.
    """
    return all(hasattr(LIB, name) for name in SYMBOL_TEXT_ENTRY_POINTS)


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


def _inspection_argtypes(handle_type: Any) -> dict[str, list[Any]]:
    return {
        "source_count": [
            handle_type,
            ctypes.c_char_p,  # const char *relation
            ctypes.POINTER(ctypes.c_int64),  # const int64_t *tuple
            ctypes.c_uint32,  # uint32_t ncols
            ctypes.c_uint64,  # uint64_t max_rows
            ctypes.POINTER(ctypes.c_uint64),  # uint64_t *out_count
        ],
        "source_key_exists": [
            handle_type,
            ctypes.c_char_p,  # const char *relation
            ctypes.c_int64,  # int64_t first_key
            ctypes.c_uint64,  # uint64_t max_rows
            ctypes.POINTER(ctypes.c_bool),  # bool *out_exists
        ],
        "source_validate": [
            handle_type,
            ctypes.c_char_p,  # const char *relation
            ctypes.c_uint32,  # uint32_t expected_ncols
        ],
        "lookup_symbol": [
            handle_type,
            ctypes.c_char_p,  # const char *symbol
            ctypes.POINTER(ctypes.c_int64),  # int64_t *out_id
            ctypes.POINTER(ctypes.c_bool),  # bool *out_found
        ],
    }


def _register() -> None:
    # Guarded like `_advanced`'s typed row entry points: an unguarded
    # attribute access would raise AttributeError at import time on an
    # older engine and take the whole package down. Each family is
    # guarded on its own predicate.
    if has_source_visit_api():
        LIB.wirelog_session_source_visit.restype = ctypes.c_int
        LIB.wirelog_session_source_visit.argtypes = _visit_argtypes(SessionHandle)
        LIB.wirelog_easy_source_visit.restype = ctypes.c_int
        LIB.wirelog_easy_source_visit.argtypes = _visit_argtypes(EasySessionHandle)
    if has_source_inspection_api():
        for prefix, handle_type in (
            ("wirelog_session_", SessionHandle),
            ("wirelog_easy_", EasySessionHandle),
        ):
            for suffix, argtypes in _inspection_argtypes(handle_type).items():
                fn = getattr(LIB, prefix + suffix)
                fn.restype = ctypes.c_int
                fn.argtypes = argtypes
    if has_symbol_text_api():
        for name, handle_type in (
            ("wirelog_session_symbol_text", SessionHandle),
            ("wirelog_easy_symbol_text", EasySessionHandle),
        ):
            fn = getattr(LIB, name)
            fn.restype = ctypes.c_int
            fn.argtypes = [
                handle_type,
                ctypes.c_int64,
                ctypes.POINTER(ctypes.c_char_p),
                ctypes.POINTER(ctypes.c_bool),
            ]


_register()
