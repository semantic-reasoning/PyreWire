# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Enums mirroring wirelog public C enums.

Values match `wirelog/wirelog.h` and `wirelog/wirelog-types.h` byte-for-byte.
Membership names drop the `WIRELOG_` prefix to read naturally on the Python
side (e.g. `ColumnType.INT32` mirrors `WIRELOG_TYPE_INT32`).
"""

from __future__ import annotations

from enum import IntEnum


class ErrorCode(IntEnum):
    """Mirrors `wirelog_error_t` from wirelog.h."""

    OK = 0
    PARSE = 1
    INVALID_IR = 2
    EXEC = 3
    MEMORY = 4
    IO = 5
    COMPOUND_SATURATED = 6
    COMPOUND_BUSY = 7
    MEMORY_BUDGET = 8
    ITERATION_LIMIT = 9
    UNKNOWN = 255


class ColumnType(IntEnum):
    """Mirrors `wirelog_column_type_t`."""

    INT32 = 0
    INT64 = 1
    UINT32 = 2
    UINT64 = 3
    FLOAT = 4
    STRING = 5
    BOOL = 6


class TypedErrorCode(IntEnum):
    """Mirrors `wirelog_typed_error_code_t`.

    Reported through `wirelog_typed_error_v1_t.code` by the typed
    insert / remove entry points.
    """

    NONE = 0
    DESCRIPTOR = 1  # the row descriptor itself is malformed
    SCHEMA = 2  # descriptor is well-formed but disagrees with the relation
    VALUE = 3  # a lane holds a value the column cannot represent


class CompoundKind(IntEnum):
    """Mirrors `wirelog_compound_kind_t`."""

    NONE = 0
    INLINE = 1
    SIDE = 2


class CmpOp(IntEnum):
    """Mirrors `wirelog_cmp_op_t`."""

    EQ = 0
    NEQ = 1
    LT = 2
    GT = 3
    LTE = 4
    GTE = 5


class ArithOp(IntEnum):
    """Mirrors `wirelog_arith_op_t`."""

    ADD = 0
    SUB = 1
    MUL = 2
    DIV = 3
    MOD = 4
    BAND = 5
    BOR = 6
    BXOR = 7
    BNOT = 8
    SHL = 9
    SHR = 10
    HASH = 11
    CRC32_ETH = 12
    CRC32_CAST = 13
    MD5 = 14
    SHA1 = 15
    SHA256 = 16
    SHA512 = 17
    HMAC_SHA256 = 18
    UUID4 = 19
    UUID5 = 20


class AggFn(IntEnum):
    """Mirrors `wirelog_agg_fn_t`."""

    COUNT = 0
    SUM = 1
    MIN = 2
    MAX = 3
    AVG = 4


class StrFn(IntEnum):
    """Mirrors `wirelog_str_fn_t`."""

    STRLEN = 0
    CAT = 1
    SUBSTR = 2
    CONTAINS = 3
    STR_PREFIX = 4
    STR_SUFFIX = 5
    STR_ORD = 6
    TO_UPPER = 7
    TO_LOWER = 8
    STR_REPLACE = 9
    TRIM = 10
    TO_STRING = 11
    TO_NUMBER = 12


class BackendKind(IntEnum):
    """Mirrors `wirelog_backend_kind_t` from wirelog-advanced.h."""

    DEFAULT = 0
    COLUMNAR = 1


class IRNodeType(IntEnum):
    """Mirrors `wirelog_ir_node_type_t` from wirelog-ir.h."""

    SCAN = 0
    PROJECT = 1
    FILTER = 2
    JOIN = 3
    FLATMAP = 4
    AGGREGATE = 5
    ANTIJOIN = 6
    UNION = 7
    SEMIJOIN = 8
    COMPOUND_INLINE = 9
    COMPOUND_SIDE = 10


class SourceQueryStatus(IntEnum):
    """Mirrors `wirelog_source_query_status_t` from wirelog-types.h.

    Returned by the host source inspection calls (wirelog >= 0.72.0; the
    visit calls need >= 0.73.0). These values are a separate namespace
    from `ErrorCode`: `4` is `BUSY` here but `MEMORY` there, so never
    pass a source-query status to `error_string()` or `check()`.
    """

    OK = 0
    INVALID_ARGUMENT = 1
    UNKNOWN_RELATION = 2
    UNSUPPORTED = 3
    BUSY = 4
    WORK_LIMIT = 5
    OVERFLOW = 6
    MEMORY = 7
    INITIALIZATION_FAILED = 8
    INTERNAL_ERROR = 9


__all__ = [
    "ErrorCode",
    "TypedErrorCode",
    "ColumnType",
    "CompoundKind",
    "CmpOp",
    "ArithOp",
    "AggFn",
    "StrFn",
    "BackendKind",
    "IRNodeType",
    "SourceQueryStatus",
]
