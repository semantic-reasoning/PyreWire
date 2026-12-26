# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""PyreWire - Python wrapper for wirelog declarative dataflow analysis."""

__version__ = "1.1.4"
__author__ = "PyreWire Contributors"
__license__ = "Apache-2.0 OR GPL-3.0-or-later"

from pyrewire._core.errors import (
    CompoundBusyError,
    CompoundSaturatedError,
    ExecError,
    InvalidIRError,
    IterationLimitError,
    MemoryBudgetError,
    ParseError,
    SourceQueryBusyError,
    SourceQueryError,
    SourceQueryUnknownRelationError,
    SourceQueryUnsupportedError,
    SourceQueryWorkLimitError,
    TypedRowError,
    WirelogError,
    WirelogInternError,
    WirelogIOError,
    WirelogMemoryError,
    WirelogModeError,
    WirelogVersionError,
)
from pyrewire._ffi._enums import (
    AggFn,
    ArithOp,
    BackendKind,
    CmpOp,
    ColumnType,
    CompoundKind,
    ErrorCode,
    IRNodeType,
    SourceQueryStatus,
    StrFn,
    TypedErrorCode,
)
from pyrewire._ffi._util import (
    agg_fn_name,
    arith_op_name,
    build_config,
    cmp_op_name,
    wirelog_version,
)
from pyrewire.asyncio_session import (
    AsyncBatchProgram,
    AsyncEasySession,
    AsyncSession,
)
from pyrewire.batch import BatchProgram, Result
from pyrewire.compound import Compound, CompoundArg
from pyrewire.helpers import (
    Delta,
    is_wirelog_print_delta,
    make_safe_print_delta,
)
from pyrewire.io_adapter import (
    IOContext,
    register_adapter,
    registered_schemes,
    unregister_adapter,
)
from pyrewire.ir import IRNode
from pyrewire.program import Column, Program, Schema, Stratum
from pyrewire.session import EasySession, Session, SourceVisitResult

__all__ = [
    "__version__",
    "Program",
    "Schema",
    "Column",
    "Stratum",
    "EasySession",
    "Session",
    "SourceVisitResult",
    "IRNode",
    "IRNodeType",
    "BatchProgram",
    "Result",
    "Compound",
    "CompoundArg",
    "Delta",
    "make_safe_print_delta",
    "is_wirelog_print_delta",
    "AsyncEasySession",
    "AsyncSession",
    "AsyncBatchProgram",
    "IOContext",
    "register_adapter",
    "unregister_adapter",
    "registered_schemes",
    "ColumnType",
    "CompoundKind",
    "BackendKind",
    "CmpOp",
    "ArithOp",
    "AggFn",
    "StrFn",
    "ErrorCode",
    "SourceQueryStatus",
    "WirelogError",
    "ParseError",
    "InvalidIRError",
    "TypedRowError",
    "TypedErrorCode",
    "ExecError",
    "WirelogMemoryError",
    "MemoryBudgetError",
    "WirelogIOError",
    "CompoundSaturatedError",
    "CompoundBusyError",
    "IterationLimitError",
    "WirelogVersionError",
    "WirelogModeError",
    "WirelogInternError",
    "SourceQueryError",
    "SourceQueryUnknownRelationError",
    "SourceQueryUnsupportedError",
    "SourceQueryBusyError",
    "SourceQueryWorkLimitError",
    "wirelog_version",
    "build_config",
    "cmp_op_name",
    "arith_op_name",
    "agg_fn_name",
]
