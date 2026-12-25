# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""ctypes structures and callback function-pointer types mirroring
wirelog's public C ABI.

Opaque handles are aliased as `ctypes.c_void_p` because their underlying
struct layouts are intentionally hidden by wirelog. The two callback
types (`OnTupleFn`, `OnDeltaFn`) are module-level CFUNCTYPE definitions
so trampoline instances created from them remain stable singletons.
"""

from __future__ import annotations

import ctypes

# --- Opaque handles (treated as void * on the wire) -------------------------
ProgramHandle = ctypes.c_void_p
ExecutorHandle = ctypes.c_void_p
ResultHandle = ctypes.c_void_p
SessionHandle = ctypes.c_void_p
EasySessionHandle = ctypes.c_void_p
InternHandle = ctypes.c_void_p
IRNodeHandle = ctypes.c_void_p
IOCtxHandle = ctypes.c_void_p

# `WIRELOG_COMPOUND_HANDLE_NULL == 0`
CompoundHandleT = ctypes.c_uint64


# --- wirelog_parse_error_t --------------------------------------------------
class ParseErrorStruct(ctypes.Structure):
    """Mirrors `wirelog_parse_error_t` from wirelog-parser.h."""

    _fields_ = [
        ("error_code", ctypes.c_int),  # wirelog_error_t
        ("message", ctypes.c_char_p),
        ("line", ctypes.c_uint32),
        ("column", ctypes.c_uint32),
        ("source", ctypes.c_char_p),
    ]


# --- wirelog_column_t -------------------------------------------------------
class ColumnStruct(ctypes.Structure):
    """Mirrors `wirelog_column_t` from wirelog-types.h."""

    _fields_ = [
        ("name", ctypes.c_char_p),
        ("type", ctypes.c_int),  # ColumnType
        ("compound_kind", ctypes.c_int),  # CompoundKind
        ("compound_functor_id", ctypes.c_uint32),
        ("compound_arity", ctypes.c_uint32),
        ("compound_inline_col_offset", ctypes.c_uint32),
    ]


# --- wirelog_schema_t -------------------------------------------------------
class SchemaStruct(ctypes.Structure):
    """Mirrors `wirelog_schema_t`."""

    _fields_ = [
        ("relation_name", ctypes.c_char_p),
        ("columns", ctypes.POINTER(ColumnStruct)),
        ("column_count", ctypes.c_uint32),
    ]


# --- wirelog_stratum_t ------------------------------------------------------
class StratumStruct(ctypes.Structure):
    """Mirrors `wirelog_stratum_t`."""

    _fields_ = [
        ("stratum_id", ctypes.c_uint32),
        ("rule_names", ctypes.POINTER(ctypes.c_char_p)),
        ("rule_count", ctypes.c_uint32),
        ("is_recursive", ctypes.c_bool),
    ]


# --- wirelog_compound_arg_t -------------------------------------------------
class CompoundArgStruct(ctypes.Structure):
    """Mirrors `wirelog_compound_arg_t`."""

    _fields_ = [
        ("type", ctypes.c_int),  # ColumnType
        ("value", ctypes.c_int64),
    ]


# --- wirelog_typed_row_v1_t -------------------------------------------------
#
# The versioned typed-row descriptor from wirelog-types.h. `struct_size`
# and `abi_version` are the forward-compatibility handshake: the C side
# rejects a descriptor whose `struct_size` it does not recognise, so both
# fields MUST be filled from the constants below rather than left zero.
#
# A row carries two schemas. The LOGICAL one (`types`, `logical_ncols`) is
# the relation's declared columns. The PHYSICAL one (`physical_types`,
# `physical_nlanes`, `physical_stride`) is the lane layout, which differs
# from the logical one only for a relation declaring an `inline` compound
# column. `lane_offsets[c]` maps logical column `c` to its first lane.
#
# FLOAT lanes hold host-order IEEE-754 binary64 bits, not a C double, so
# every float crosses this boundary through an explicit bit reinterpret.


class TypedRowStruct(ctypes.Structure):
    """Mirrors `wirelog_typed_row_v1_t` from wirelog-types.h."""

    _fields_ = [
        ("struct_size", ctypes.c_uint32),
        ("abi_version", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("logical_ncols", ctypes.c_uint32),
        ("physical_nlanes", ctypes.c_uint32),
        ("physical_stride", ctypes.c_uint32),
        ("types", ctypes.POINTER(ctypes.c_uint32)),
        ("lane_offsets", ctypes.POINTER(ctypes.c_uint32)),
        ("physical_types", ctypes.POINTER(ctypes.c_uint32)),
        ("lanes", ctypes.POINTER(ctypes.c_uint64)),
    ]


class TypedErrorStruct(ctypes.Structure):
    """Mirrors `wirelog_typed_error_v1_t`.

    `message` is a CALLER-owned buffer; wirelog writes into it only when
    `message_capacity` is non-zero. Pass `POINTER(c_char)` rather than
    `c_char_p` so ctypes hands the C side a writeable pointer instead of
    an immutable `bytes`.
    """

    _fields_ = [
        ("struct_size", ctypes.c_uint32),
        ("code", ctypes.c_uint32),
        ("row_index", ctypes.c_uint32),
        ("logical_col", ctypes.c_uint32),
        ("message", ctypes.POINTER(ctypes.c_char)),
        ("message_capacity", ctypes.c_uint32),
    ]


TYPED_ROW_STRUCT_SIZE = ctypes.sizeof(TypedRowStruct)
TYPED_ERROR_STRUCT_SIZE = ctypes.sizeof(TypedErrorStruct)
TYPED_ROW_ABI_VERSION = 1

# wirelog reports "not applicable" for the row / column fields of a typed
# error as UINT32_MAX rather than 0, which is a valid index.
TYPED_ERROR_NO_INDEX = 0xFFFFFFFF

# Bytes reserved for the engine's bounded diagnostic message.
TYPED_ERROR_MESSAGE_CAPACITY = 256


# --- wirelog_easy_open_opts_t -----------------------------------------------
class EasyOpenOptsStruct(ctypes.Structure):
    """Mirrors `wirelog_easy_open_opts_t`. `size` MUST be set to
    `EASY_OPEN_OPTS_SIZE` so the C side accepts the struct."""

    _fields_ = [
        ("size", ctypes.c_uint32),
        ("num_workers", ctypes.c_uint32),
        ("eager_build", ctypes.c_bool),
        ("_reserved", ctypes.c_void_p),
    ]


EASY_OPEN_OPTS_SIZE = ctypes.sizeof(EasyOpenOptsStruct)


# --- Callback function-pointer types ---------------------------------------
#
# Module-level CFUNCTYPE definitions so trampoline instances are stable
# singletons. Defining them inside functions would create a fresh type per
# call and break wirelog's pointer-equality identification of the callback.

OnTupleFn = ctypes.CFUNCTYPE(
    None,  # void return
    ctypes.c_char_p,  # const char *relation
    ctypes.POINTER(ctypes.c_int64),  # const int64_t *row
    ctypes.c_uint32,  # uint32_t ncols
    ctypes.c_void_p,  # void *user_data
)

OnDeltaFn = ctypes.CFUNCTYPE(
    None,
    ctypes.c_char_p,
    ctypes.POINTER(ctypes.c_int64),
    ctypes.c_uint32,
    ctypes.c_int32,  # int32_t diff (+1 / -1)
    ctypes.c_void_p,
)

# `wirelog_on_typed_tuple_fn`. The descriptor and its lane storage are
# owned by the library only for the duration of the call, so a trampoline
# must copy out anything it wants to keep.
OnTypedTupleFn = ctypes.CFUNCTYPE(
    None,
    ctypes.c_char_p,  # const char *relation
    ctypes.POINTER(TypedRowStruct),  # const wirelog_typed_row_v1_t *row
    ctypes.c_int32,  # int32_t diff (+1 / -1)
    ctypes.c_void_p,  # void *user_data
)


# `wirelog_source_row_fn` (wirelog >= 0.73.0). `lanes` is valid only for
# the duration of the call; return true to receive the next row, false to
# stop the visit. The callback must return normally.
SourceRowFn = ctypes.CFUNCTYPE(
    ctypes.c_bool,  # bool return
    ctypes.POINTER(ctypes.c_int64),  # const int64_t *lanes
    ctypes.c_uint32,  # uint32_t ncols
    ctypes.c_void_p,  # void *user_data
)


# --- wirelog_io_adapter_t (ABI version 3) ----------------------------------
#
# The adapter struct stores function pointers using a fixed CFUNCTYPE
# signature documented in `wirelog/io/io_adapter.h`. The struct must remain
# alive for the lifetime of the registration; see `pyrewire.io_adapter` (M6)
# for the keep-alive registry that owns instances of this struct.

_IOReadFn = ctypes.CFUNCTYPE(
    ctypes.c_int,
    IOCtxHandle,
    ctypes.POINTER(ctypes.POINTER(ctypes.c_int64)),
    ctypes.POINTER(ctypes.c_uint32),
    ctypes.c_void_p,
)

_IOValidateFn = ctypes.CFUNCTYPE(
    ctypes.c_int,
    IOCtxHandle,
    # `POINTER(c_char)` (not `c_char_p`) so the Python trampoline
    # receives a writeable pointer it can `memmove` into; `c_char_p`
    # surfaces as a read-only `bytes` and would silently drop the
    # message wirelog expects to read back.
    ctypes.POINTER(ctypes.c_char),
    ctypes.c_size_t,
    ctypes.c_void_p,
)


class IOAdapterStruct(ctypes.Structure):
    """Mirrors `wirelog_io_adapter_t` from io/io_adapter.h."""

    _fields_ = [
        ("abi_version", ctypes.c_uint32),
        ("scheme", ctypes.c_char_p),
        ("description", ctypes.c_char_p),
        ("read", _IOReadFn),
        ("validate", _IOValidateFn),
        ("user_data", ctypes.c_void_p),
    ]


# ABI 3 (wirelog 0.74.0) differs from ABI 2 only in what
# `wirelog_io_ctx_intern_string` returns: the symbol id itself, where ABI 2
# returned the id plus one. The registry accepts only its own version.
WIRELOG_IO_ABI_VERSION = 3


__all__ = [
    # Handles
    "ProgramHandle",
    "ExecutorHandle",
    "ResultHandle",
    "SessionHandle",
    "EasySessionHandle",
    "InternHandle",
    "IRNodeHandle",
    "IOCtxHandle",
    "CompoundHandleT",
    # Structs
    "ParseErrorStruct",
    "ColumnStruct",
    "SchemaStruct",
    "StratumStruct",
    "CompoundArgStruct",
    "TypedRowStruct",
    "TypedErrorStruct",
    "EasyOpenOptsStruct",
    "IOAdapterStruct",
    # Constants
    "EASY_OPEN_OPTS_SIZE",
    "TYPED_ROW_STRUCT_SIZE",
    "TYPED_ERROR_STRUCT_SIZE",
    "TYPED_ROW_ABI_VERSION",
    "TYPED_ERROR_NO_INDEX",
    "TYPED_ERROR_MESSAGE_CAPACITY",
    "WIRELOG_IO_ABI_VERSION",
    # Callback types
    "OnTupleFn",
    "OnDeltaFn",
    "OnTypedTupleFn",
    "SourceRowFn",
]
