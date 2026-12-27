# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for `pyrewire._core.errors`."""

from __future__ import annotations

import copy
import ctypes
import ctypes.util
import inspect
import pickle

import pytest

import pyrewire._core.errors as _errors_module
from pyrewire._core.errors import (
    _CODE_TO_CLS,
    _FALLBACK_TEXT,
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
    check,
    error_string,
    raise_for_source_status,
)
from pyrewire._ffi import LIB
from pyrewire._ffi._enums import ErrorCode, SourceQueryStatus, TypedErrorCode


def test_check_ok_is_noop():
    assert check(0) is None
    assert check(int(ErrorCode.OK)) is None


@pytest.mark.parametrize(
    "code, cls",
    [
        (ErrorCode.PARSE, ParseError),
        (ErrorCode.INVALID_IR, InvalidIRError),
        (ErrorCode.EXEC, ExecError),
        (ErrorCode.MEMORY, WirelogMemoryError),
        (ErrorCode.IO, WirelogIOError),
        (ErrorCode.COMPOUND_SATURATED, CompoundSaturatedError),
        (ErrorCode.COMPOUND_BUSY, CompoundBusyError),
        (ErrorCode.MEMORY_BUDGET, MemoryBudgetError),
        (ErrorCode.ITERATION_LIMIT, IterationLimitError),
    ],
)
def test_check_raises_matching_subclass(code, cls):
    with pytest.raises(cls) as exc:
        check(int(code))
    assert type(exc.value) is cls
    assert exc.value.code == int(code)
    assert ErrorCode(exc.value.code) is code
    assert isinstance(exc.value, WirelogError)


def test_every_error_code_maps_to_a_class():
    """A code added to `ErrorCode` must be mapped in `check()` with it."""
    unmapped = {int(ErrorCode.OK), int(ErrorCode.UNKNOWN)}
    assert set(_CODE_TO_CLS) == {int(c) for c in ErrorCode} - unmapped


def test_memory_budget_error_is_a_wirelog_memory_error():
    """Handlers written for `WirelogMemoryError` keep catching budget refusals."""
    assert issubclass(MemoryBudgetError, WirelogMemoryError)
    assert not issubclass(MemoryBudgetError, MemoryError)
    with pytest.raises(WirelogMemoryError):
        check(int(ErrorCode.MEMORY_BUDGET))


def test_iteration_limit_error_is_neither_exec_nor_memory():
    assert issubclass(IterationLimitError, WirelogError)
    assert not issubclass(IterationLimitError, (ExecError, WirelogMemoryError))


def test_new_error_classes_are_exported():
    import pyrewire

    for name in ("MemoryBudgetError", "IterationLimitError"):
        assert name in pyrewire.__all__
        assert getattr(pyrewire, name) is getattr(_errors_module, name)


def test_check_unknown_code_falls_back_to_base():
    with pytest.raises(WirelogError) as exc:
        check(99)
    # 99 is not in _CODE_TO_CLS but also not OK, so the base class fires.
    assert type(exc.value) is WirelogError
    assert exc.value.code == 99


@pytest.mark.parametrize("code", [2**32 + 3, 2**40, -(2**31) - 1])
def test_error_string_out_of_c_int_range_skips_wirelog_and_does_not_wrap(monkeypatch, code):
    """#269: values outside signed 32-bit C int skip wirelog_error_string."""
    called: list[int] = []

    def fake_fn(c: int) -> bytes:
        called.append(c)
        return b"wrapped"

    monkeypatch.setattr(_errors_module, "_ERROR_STRING_FN", fake_fn)
    assert error_string(code) == f"wirelog_error_t={code}"
    assert called == []


def test_check_out_of_c_int_range_preserves_code_and_message():
    """#269: check(2**32 + 3) raises base WirelogError with raw code and message."""
    code = 2**32 + 3
    with pytest.raises(WirelogError) as exc:
        check(code)
    assert type(exc.value) is WirelogError
    assert str(exc.value) == f"wirelog_error_t={code}"
    assert exc.value.code == code


@pytest.mark.parametrize("code", [-(2**31), 2**31 - 1])
def test_error_string_at_c_int_boundaries_uses_wirelog_fn(monkeypatch, code):
    """#269: signed 32-bit C int boundaries still pass through _ERROR_STRING_FN."""
    called: list[int] = []

    def fake_fn(c: int) -> bytes:
        called.append(c)
        return b"boundary"

    monkeypatch.setattr(_errors_module, "_ERROR_STRING_FN", fake_fn)
    assert error_string(code) == "boundary"
    assert called == [code]


def test_error_string_returns_str_for_each_known_code():
    for code in _FALLBACK_TEXT:
        s = error_string(code)
        assert isinstance(s, str)
        assert s  # non-empty


def test_fallback_text_covers_every_error_code():
    """A code added to `ErrorCode` must get fallback text with it."""
    assert set(_FALLBACK_TEXT) == {int(c) for c in ErrorCode}


@pytest.mark.parametrize(
    "code, text",
    [
        (ErrorCode.MEMORY_BUDGET, "memory budget exhausted"),
        (ErrorCode.ITERATION_LIMIT, "iteration limit reached"),
    ],
)
def test_fallback_text_matches_wirelog_wording(code, text):
    assert _FALLBACK_TEXT[int(code)] == text
    assert error_string(int(code)) == text


def _wirelog_error_name(code: int) -> bytes | None:
    """Call `wirelog_error_name` without changing the shared `LIB` handle."""
    proto = ctypes.CFUNCTYPE(ctypes.c_char_p, ctypes.c_int)
    fn = proto(("wirelog_error_name", LIB))
    return fn(code)  # type: ignore[no-any-return]


@pytest.mark.parametrize("code", list(ErrorCode), ids=lambda c: c.name)
def test_error_code_names_match_wirelog(code):
    """Each `ErrorCode` member mirrors the wirelog code of the same name."""
    expected = "WIRELOG_OK" if code is ErrorCode.OK else f"WIRELOG_ERR_{code.name}"
    assert _wirelog_error_name(int(code)) == expected.encode()


def test_wirelog_has_no_error_code_past_the_mirrored_ones():
    """wirelog names no code after ITERATION_LIMIT, so `ErrorCode` is complete.

    This fails on purpose when a newer wirelog adds a code. Add the code to
    `ErrorCode` and `_FALLBACK_TEXT`, and map it in `check()`.
    """
    assert _wirelog_error_name(int(ErrorCode.ITERATION_LIMIT) + 1) is None


# --- unmapped codes keep the raw value and wirelog's name (#265) ------------

_FUTURE_CODE = int(ErrorCode.ITERATION_LIMIT) + 1


def _raise_check(code: int) -> WirelogError:
    with pytest.raises(WirelogError) as info:
        check(code)
    return info.value


def test_unmapped_code_keeps_raw_value_and_appends_the_name(monkeypatch):
    monkeypatch.setattr(_errors_module, "_ERROR_NAME_FN", lambda code: b"WIRELOG_ERR_FUTURE")
    exc = _raise_check(_FUTURE_CODE)
    assert type(exc) is WirelogError
    assert exc.code == _FUTURE_CODE
    assert str(exc) == f"{error_string(_FUTURE_CODE)} (WIRELOG_ERR_FUTURE)"


def test_unmapped_code_unnamed_by_the_real_library_keeps_the_text():
    exc = _raise_check(_FUTURE_CODE)
    assert type(exc) is WirelogError
    assert exc.code == _FUTURE_CODE
    assert str(exc) == error_string(_FUTURE_CODE)


def _name_fn_raises(code: int) -> bytes | None:
    raise ctypes.ArgumentError("boom")


@pytest.mark.parametrize(
    "fn",
    [None, lambda code: None, lambda code: b"", _name_fn_raises],
    ids=["missing", "null", "empty", "raises"],
)
def test_unmapped_code_without_a_name_keeps_the_text(monkeypatch, fn):
    monkeypatch.setattr(_errors_module, "_ERROR_NAME_FN", fn)
    exc = _raise_check(_FUTURE_CODE)
    assert type(exc) is WirelogError
    assert exc.code == _FUTURE_CODE
    assert str(exc) == error_string(_FUTURE_CODE)


def test_unknown_code_keeps_255_and_gains_its_name():
    exc = _raise_check(int(ErrorCode.UNKNOWN))
    assert type(exc) is WirelogError
    assert exc.code == int(ErrorCode.UNKNOWN)
    assert str(exc) == f"{error_string(int(ErrorCode.UNKNOWN))} (WIRELOG_ERR_UNKNOWN)"


def test_code_outside_c_int_range_gets_no_name():
    """A value that would wrap in a C ``int`` is not looked up by name."""
    code = 2**32 + int(ErrorCode.EXEC)
    exc = _raise_check(code)
    assert exc.code == code
    assert "WIRELOG_ERR_EXEC" not in str(exc)


def test_mapped_code_sets_no_instance_code():
    exc = _raise_check(int(ErrorCode.EXEC))
    assert type(exc) is ExecError
    assert "code" not in vars(exc)


@pytest.mark.parametrize("code", [_FUTURE_CODE, int(ErrorCode.UNKNOWN)])
def test_unmapped_code_survives_pickle_and_copy(code):
    exc = _raise_check(code)
    for label, new in _round_trips(exc):
        _assert_same_error(new, exc)
        assert new.code == code, label


@pytest.mark.parametrize("code", [int(ErrorCode.EXEC), _FUTURE_CODE, int(ErrorCode.UNKNOWN)])
def test_error_name_loader_matches_wirelog(code):
    fn = _errors_module._load_error_name_fn()
    assert fn is not None
    assert fn(code) == _wirelog_error_name(code)


def test_error_name_loader_returns_none_without_the_symbol(monkeypatch):
    libm = ctypes.util.find_library("m") or ctypes.util.find_library("msvcrt")
    if libm is None:
        pytest.skip("no C library without wirelog symbols to load")
    monkeypatch.setattr(_errors_module, "LIB", ctypes.CDLL(libm))
    assert _errors_module._load_error_name_fn() is None


def test_error_string_unknown_code_does_not_raise():
    """Unknown codes get either libwirelog's placeholder text or the
    PyreWire synthetic text. Contract: non-empty string, never raises."""
    s = error_string(7777)
    assert isinstance(s, str)
    assert s


def test_parse_error_carries_optional_fields():
    e = ParseError("bad token", line=3, column=12, source="x.dl")
    assert str(e) == "bad token"
    assert e.line == 3
    assert e.column == 12
    assert e.source == "x.dl"
    assert e.code == int(ErrorCode.PARSE)


def test_parse_error_defaults_are_none():
    e = ParseError("oops")
    assert e.line is None
    assert e.column is None
    assert e.source is None


def test_pyrewire_only_exceptions_inherit_from_wirelog_error():
    for cls in (WirelogVersionError, WirelogModeError, WirelogInternError):
        assert issubclass(cls, WirelogError)


def test_wirelog_memory_error_is_not_builtin_memory_error():
    """Subclassing built-in MemoryError causes interpreter surprises around
    recursion limits; the PyreWire variant is intentionally distinct."""
    assert not issubclass(WirelogMemoryError, MemoryError)


def test_check_uses_error_string_text():
    """The exception message must include the human-readable error text,
    whether it comes from libwirelog or the fallback table."""
    try:
        check(int(ErrorCode.PARSE))
    except ParseError as exc:
        assert str(exc) == error_string(int(ErrorCode.PARSE))


def _public_wirelog_error_classes() -> list[type]:
    """Return every WirelogError subclass defined in the errors module."""
    results = []
    for _name, obj in inspect.getmembers(_errors_module, inspect.isclass):
        if issubclass(obj, WirelogError) and obj.__module__ == _errors_module.__name__:
            results.append(obj)
    return results


@pytest.mark.parametrize("cls", _public_wirelog_error_classes())
def test_exception_class_has_nontrivial_docstring(cls: type) -> None:
    """Every WirelogError subclass defined in the errors module must have its
    own non-trivial docstring (stripped length >= 30 chars).

    The test is self-discovering: it enumerates classes whose
    ``__module__`` matches the errors module, so future additions are
    covered automatically without updating this test.  The threshold of
    30 characters is chosen to reject placeholder stubs (e.g. ``"..."`` or
    a bare one-liner like ``"An error."``) while accepting any real
    sentence.
    """
    _MIN_DOC_LEN = 30
    doc = cls.__dict__.get("__doc__")
    assert doc is not None, f"{cls.__name__} is missing its own docstring"
    assert len(doc.strip()) >= _MIN_DOC_LEN, (
        f"{cls.__name__} docstring is too short "
        f"({len(doc.strip())} < {_MIN_DOC_LEN} chars): {doc!r}"
    )


# --- source query statuses (#205) ----------------------------------------


def test_source_status_ok_does_not_raise():
    raise_for_source_status(int(SourceQueryStatus.OK), relation="r", visited=3, max_rows=10)


@pytest.mark.parametrize(
    "status,cls",
    [
        (SourceQueryStatus.UNKNOWN_RELATION, SourceQueryUnknownRelationError),
        (SourceQueryStatus.UNSUPPORTED, SourceQueryUnsupportedError),
        (SourceQueryStatus.BUSY, SourceQueryBusyError),
        (SourceQueryStatus.WORK_LIMIT, SourceQueryWorkLimitError),
        (SourceQueryStatus.INVALID_ARGUMENT, SourceQueryError),
        (SourceQueryStatus.OVERFLOW, SourceQueryError),
        (SourceQueryStatus.MEMORY, SourceQueryError),
        (SourceQueryStatus.INITIALIZATION_FAILED, SourceQueryError),
        (SourceQueryStatus.INTERNAL_ERROR, SourceQueryError),
    ],
)
def test_source_status_maps_to_class(status, cls):
    with pytest.raises(SourceQueryError) as info:
        raise_for_source_status(int(status), relation="edge", visited=2, max_rows=2)
    exc = info.value
    assert type(exc) is cls
    assert isinstance(exc, WirelogError)
    assert exc.status == status
    assert isinstance(exc.status, SourceQueryStatus)
    assert exc.relation == "edge"
    assert exc.visited == 2
    assert exc.max_rows == 2
    # The status namespace overlaps wirelog_error_t numerically; the
    # message must come from the status, never from error_string().
    assert status.name in str(exc)
    assert "edge" in str(exc)
    assert exc.code == int(ErrorCode.UNKNOWN)


def test_source_status_busy_is_not_memory_text():
    with pytest.raises(SourceQueryBusyError) as info:
        raise_for_source_status(int(SourceQueryStatus.BUSY), relation="r", visited=0, max_rows=1)
    assert error_string(int(ErrorCode.MEMORY)) not in str(info.value)


def test_source_status_work_limit_reports_visited_and_bound():
    with pytest.raises(SourceQueryWorkLimitError) as info:
        raise_for_source_status(
            int(SourceQueryStatus.WORK_LIMIT), relation="r", visited=5, max_rows=5
        )
    assert "max_rows=5" in str(info.value)
    assert info.value.visited == 5


def test_source_status_unknown_value_keeps_raw_int():
    with pytest.raises(SourceQueryError) as info:
        raise_for_source_status(42, relation="r", visited=0, max_rows=None)
    exc = info.value
    assert type(exc) is SourceQueryError
    assert exc.status == 42
    assert not isinstance(exc.status, SourceQueryStatus)
    assert exc.max_rows is None


def test_source_query_errors_exported_from_package():
    import pyrewire

    for name in (
        "SourceQueryError",
        "SourceQueryBusyError",
        "SourceQueryUnknownRelationError",
        "SourceQueryUnsupportedError",
        "SourceQueryWorkLimitError",
        "SourceQueryStatus",
    ):
        assert name in pyrewire.__all__
        assert getattr(pyrewire, name) is not None


# --- source inspection operations (#208) ---------------------------------


@pytest.mark.parametrize("operation", ["source_count", "source_key_exists"])
def test_source_status_work_limit_outside_visit(operation):
    with pytest.raises(SourceQueryWorkLimitError) as info:
        raise_for_source_status(
            int(SourceQueryStatus.WORK_LIMIT),
            relation="edge",
            visited=0,
            max_rows=3,
            operation=operation,
        )
    text = str(info.value)
    assert text.startswith(f"{operation} on 'edge' failed: WORK_LIMIT")
    assert "max_rows=3" in text
    assert "visited" not in text
    assert "resumable" not in text
    assert info.value.visited == 0


def test_source_status_lookup_without_relation():
    with pytest.raises(SourceQueryBusyError) as info:
        raise_for_source_status(
            int(SourceQueryStatus.BUSY),
            relation="",
            visited=0,
            max_rows=None,
            operation="lookup_symbol",
        )
    assert str(info.value) == "lookup_symbol failed: BUSY"
    assert info.value.relation == ""


def test_source_status_visit_message_unchanged_by_default():
    with pytest.raises(SourceQueryError) as info:
        raise_for_source_status(
            int(SourceQueryStatus.UNSUPPORTED), relation="r", visited=0, max_rows=1
        )
    assert str(info.value) == "source query on 'r' failed: UNSUPPORTED"


def test_source_status_detail_is_appended():
    with pytest.raises(SourceQueryBusyError) as info:
        raise_for_source_status(
            int(SourceQueryStatus.BUSY),
            relation="edge",
            visited=0,
            max_rows=10,
            operation="source_count",
            detail="while looking up symbol 'a'",
        )
    assert str(info.value) == "source_count on 'edge' failed: BUSY (while looking up symbol 'a')"
    assert (info.value.relation, info.value.max_rows) == ("edge", 10)


@pytest.mark.parametrize("operation", ["visit", "source_count", "lookup_symbol"])
def test_source_status_detail_none_changes_nothing(operation):
    kwargs = dict(relation="r", visited=0, max_rows=1, operation=operation)
    with pytest.raises(SourceQueryError) as plain:
        raise_for_source_status(int(SourceQueryStatus.UNSUPPORTED), **kwargs)
    with pytest.raises(SourceQueryError) as explicit:
        raise_for_source_status(int(SourceQueryStatus.UNSUPPORTED), detail=None, **kwargs)
    assert str(explicit.value) == str(plain.value)


# --- pickle / copy round-trips (#209) ---------------------------------------


def _error_classes() -> list[type[BaseException]]:
    """Every exception class defined in `pyrewire._core.errors`."""
    return sorted(
        (
            obj
            for obj in vars(_errors_module).values()
            if isinstance(obj, type)
            and issubclass(obj, BaseException)
            and obj.__module__ == _errors_module.__name__
        ),
        key=lambda cls: cls.__name__,
    )


def _sample(cls: type[BaseException]) -> BaseException:
    """Build a representative instance of `cls` with every field set."""
    if issubclass(cls, SourceQueryError):
        return cls(
            "source query on 'r' failed: WORK_LIMIT",
            status=SourceQueryStatus.WORK_LIMIT,
            relation="r",
            visited=3,
            max_rows=3,
        )
    if issubclass(cls, TypedRowError):
        return cls(
            "typed insert rejected",
            typed_code=TypedErrorCode.VALUE,
            row_index=2,
            column=1,
            engine_message="lane 1 out of range",
        )
    if issubclass(cls, ParseError):
        return cls("bad token", line=3, column=7, source="prog.dl")
    return cls("boom")


def _round_trips(exc: BaseException) -> list[tuple[str, BaseException]]:
    out = [
        (f"pickle-{proto}", pickle.loads(pickle.dumps(exc, protocol=proto)))
        for proto in range(pickle.HIGHEST_PROTOCOL + 1)
    ]
    out.append(("copy", copy.copy(exc)))
    out.append(("deepcopy", copy.deepcopy(exc)))
    return out


def _assert_same_error(new: BaseException, old: BaseException) -> None:
    assert type(new) is type(old)
    assert new.args == old.args
    assert str(new) == str(old)
    assert vars(new) == vars(old)
    assert getattr(new, "code", None) == getattr(old, "code", None)


def test_error_classes_are_discovered():
    names = {cls.__name__ for cls in _error_classes()}
    assert {"SourceQueryError", "SourceQueryWorkLimitError", "TypedRowError"} <= names


@pytest.mark.parametrize("cls", _error_classes(), ids=lambda cls: cls.__name__)
def test_every_error_round_trips_through_pickle_and_copy(cls):
    old = _sample(cls)
    old.add_note("raised in a worker")
    for how, new in _round_trips(old):
        _assert_same_error(new, old)
        assert new.__notes__ == ["raised in a worker"], how


@pytest.mark.parametrize(
    "cls",
    [cls for cls in _error_classes() if issubclass(cls, SourceQueryError)],
    ids=lambda cls: cls.__name__,
)
def test_source_query_status_member_survives(cls):
    old = _sample(cls)
    for how, new in _round_trips(old):
        assert new.status is SourceQueryStatus.WORK_LIMIT, how
        assert (new.relation, new.visited, new.max_rows) == ("r", 3, 3), how


def test_source_query_raw_status_and_missing_bound_survive():
    old = SourceQueryError("source query failed: 99", status=99, relation="", max_rows=None)
    for how, new in _round_trips(old):
        assert type(new.status) is int, how
        assert new.status == 99, how
        assert new.max_rows is None, how
        assert new.visited == 0, how


def test_typed_row_error_fields_survive():
    old = _sample(TypedRowError)
    for how, new in _round_trips(old):
        assert new.typed_code is TypedErrorCode.VALUE, how
        assert (new.row_index, new.column, new.engine_message) == (
            2,
            1,
            "lane 1 out of range",
        ), how


def test_error_raised_and_caught_round_trips():
    try:
        raise_for_source_status(
            int(SourceQueryStatus.WORK_LIMIT), relation="r", visited=5, max_rows=5
        )
    except SourceQueryWorkLimitError as exc:
        new = pickle.loads(pickle.dumps(exc))
    assert isinstance(new, SourceQueryWorkLimitError)
    assert (new.visited, new.max_rows, new.relation) == (5, 5, "r")
    assert str(new).startswith("source query on 'r' failed: WORK_LIMIT")
