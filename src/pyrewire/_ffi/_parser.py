# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Raw ctypes bindings for wirelog's parser, program introspection, and
optimizer / fact-loading entry points.

Covers:

- `wirelog_parse`, `wirelog_parse_string`, `wirelog_parse_with_error_info`
- `wirelog_program_free`
- `wirelog_program_get_stratum_count`, `wirelog_program_get_stratum`
- `wirelog_program_get_rule_count`
- `wirelog_program_get_schema`, `wirelog_program_is_stratified`
- `wirelog_program_get_facts`, `wirelog_program_get_intern`
- `wirelog_intern_reverse` (wirelog >= 0.74.0)
- `wirelog_program_get_relation_ir` (post-wirelog#860; absent on older builds)
- `wirelog_load_all_facts`, `wirelog_load_input_files`
- `wirelog_optimize`, `wirelog_optimizer_debug`

This module only registers argtypes/restype on the shared `LIB` handle.
The high-level `Program` class (issue #14), `Program.facts` (issue #15),
and `BatchProgram` (issue #17) build on top.
"""

from __future__ import annotations

import ctypes

from . import LIB
from ._owned import OwnedProgram
from ._types import (
    InternHandle,
    IRNodeHandle,
    ParseErrorStruct,
    ProgramHandle,
    SchemaStruct,
    StratumStruct,
)

INTERN_REVERSE_MIN_WIRELOG = "0.74.0"


def has_intern_reverse_api() -> bool:
    """Whether the loaded libwirelog exports `wirelog_intern_reverse`.

    False on any engine older than 0.74.0.
    """
    return hasattr(LIB, "wirelog_intern_reverse")


def _register() -> None:
    err = ctypes.POINTER(ctypes.c_int)

    LIB.wirelog_parse.restype = OwnedProgram
    LIB.wirelog_parse.argtypes = [ctypes.c_char_p, err]

    LIB.wirelog_parse_string.restype = OwnedProgram
    LIB.wirelog_parse_string.argtypes = [ctypes.c_char_p, err]

    LIB.wirelog_parse_with_error_info.restype = OwnedProgram
    LIB.wirelog_parse_with_error_info.argtypes = [
        ctypes.c_char_p,
        ctypes.POINTER(ParseErrorStruct),
    ]

    LIB.wirelog_program_free.restype = None
    LIB.wirelog_program_free.argtypes = [ProgramHandle]

    LIB.wirelog_program_get_stratum_count.restype = ctypes.c_uint32
    LIB.wirelog_program_get_stratum_count.argtypes = [ProgramHandle]

    LIB.wirelog_program_get_stratum.restype = ctypes.POINTER(StratumStruct)
    LIB.wirelog_program_get_stratum.argtypes = [ProgramHandle, ctypes.c_uint32]

    LIB.wirelog_program_get_rule_count.restype = ctypes.c_uint32
    LIB.wirelog_program_get_rule_count.argtypes = [ProgramHandle]

    LIB.wirelog_program_get_schema.restype = ctypes.POINTER(SchemaStruct)
    LIB.wirelog_program_get_schema.argtypes = [ProgramHandle, ctypes.c_char_p]

    LIB.wirelog_program_is_stratified.restype = ctypes.c_bool
    LIB.wirelog_program_is_stratified.argtypes = [ProgramHandle]

    LIB.wirelog_program_get_facts.restype = ctypes.c_int
    LIB.wirelog_program_get_facts.argtypes = [
        ProgramHandle,
        ctypes.c_char_p,
        ctypes.POINTER(ctypes.POINTER(ctypes.c_int64)),
        ctypes.POINTER(ctypes.c_uint32),
        ctypes.POINTER(ctypes.c_uint32),
    ]

    LIB.wirelog_program_get_intern.restype = InternHandle
    LIB.wirelog_program_get_intern.argtypes = [ProgramHandle]

    if has_intern_reverse_api():
        LIB.wirelog_intern_reverse.restype = ctypes.c_char_p
        LIB.wirelog_intern_reverse.argtypes = [InternHandle, ctypes.c_int64]

    # wirelog#860: per-relation IR root accessor. Registered guardedly
    # because older libwirelog builds (<= 0.41.0) do not export it.
    if hasattr(LIB, "wirelog_program_get_relation_ir"):
        LIB.wirelog_program_get_relation_ir.restype = IRNodeHandle
        LIB.wirelog_program_get_relation_ir.argtypes = [
            ProgramHandle,
            ctypes.c_char_p,
        ]

    LIB.wirelog_load_all_facts.restype = ctypes.c_int
    LIB.wirelog_load_all_facts.argtypes = [ProgramHandle, ctypes.c_void_p]

    LIB.wirelog_load_input_files.restype = ctypes.c_int
    LIB.wirelog_load_input_files.argtypes = [ProgramHandle, ctypes.c_void_p]

    LIB.wirelog_optimize.restype = ctypes.c_bool
    LIB.wirelog_optimize.argtypes = [ProgramHandle, err]

    LIB.wirelog_optimizer_debug.restype = None
    LIB.wirelog_optimizer_debug.argtypes = [ProgramHandle]


_register()
