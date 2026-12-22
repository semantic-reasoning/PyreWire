# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Raw ctypes bindings for wirelog's batch-executor surface (#16).

Covers:

- `wirelog_executor_create(prog, &error) -> wirelog_executor_t *`
- `wirelog_executor_free(exec) -> void`
- `wirelog_load_facts_from_csv(exec, rel, csv, &error) -> bool`
- `wirelog_evaluate(exec, &error) -> wirelog_result_t *`
- `wirelog_result_get_relation(res, rel) -> const void *`
- `wirelog_result_relation_cardinality(res, rel) -> uint64_t`
- `wirelog_result_write_csv(res, rel, path, &error) -> bool`
- `wirelog_result_free(res) -> void`

The high-level `BatchProgram` (#17) and `Result` (#18) build on top.
"""

from __future__ import annotations

import ctypes
from typing import Any

from . import LIB
from ._owned import OwnedExecutor, OwnedProgram, OwnedResult
from ._types import ExecutorHandle, ProgramHandle, ResultHandle


def _borrow_program(result: Any, _function: Any, args: tuple[Any, ...]) -> Any:
    """Let the new executor borrow its program before ctypes returns it.

    If a signal handler raises later, the executor is still freed before the
    program. The caller keeps the program alive during the call by lending it
    to another owner first, so it is not refused here.
    """
    program = args[0]
    if result and isinstance(program, OwnedProgram):
        program._add(result)
    return result


def _register() -> None:
    err = ctypes.POINTER(ctypes.c_int)

    LIB.wirelog_executor_create.restype = OwnedExecutor
    LIB.wirelog_executor_create.argtypes = [ProgramHandle, err]
    LIB.wirelog_executor_create.errcheck = _borrow_program

    LIB.wirelog_executor_free.restype = None
    LIB.wirelog_executor_free.argtypes = [ExecutorHandle]

    LIB.wirelog_load_facts_from_csv.restype = ctypes.c_bool
    LIB.wirelog_load_facts_from_csv.argtypes = [
        ExecutorHandle,
        ctypes.c_char_p,
        ctypes.c_char_p,
        err,
    ]

    LIB.wirelog_evaluate.restype = OwnedResult
    LIB.wirelog_evaluate.argtypes = [ExecutorHandle, err]

    LIB.wirelog_result_get_relation.restype = ctypes.c_void_p
    LIB.wirelog_result_get_relation.argtypes = [ResultHandle, ctypes.c_char_p]

    LIB.wirelog_result_relation_cardinality.restype = ctypes.c_uint64
    LIB.wirelog_result_relation_cardinality.argtypes = [
        ResultHandle,
        ctypes.c_char_p,
    ]

    LIB.wirelog_result_write_csv.restype = ctypes.c_bool
    LIB.wirelog_result_write_csv.argtypes = [
        ResultHandle,
        ctypes.c_char_p,
        ctypes.c_char_p,
        err,
    ]

    LIB.wirelog_result_free.restype = None
    LIB.wirelog_result_free.argtypes = [ResultHandle]


_register()
