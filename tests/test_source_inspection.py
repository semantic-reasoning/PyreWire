# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Tests for host source inspection on the session classes (#208).

`source_count`, `source_key_exists`, `source_validate` and
`lookup_symbol` report on the rows the host inserted and has not
removed -- never rows derived by rules -- without evaluating and
without interning.
"""

from __future__ import annotations

import pytest

import pyrewire.session as session_mod
from pyrewire import (
    ExecError,
    SourceQueryBusyError,
    SourceQueryError,
    SourceQueryStatus,
    SourceQueryUnknownRelationError,
    SourceQueryUnsupportedError,
    SourceQueryWorkLimitError,
    WirelogVersionError,
)
from pyrewire._ffi import LIB
from pyrewire._ffi._source import has_source_inspection_api, has_source_visit_api
from pyrewire.program import Program
from pyrewire.session import EasySession, Session, _Mode

pytestmark = pytest.mark.skipif(
    not has_source_inspection_api(),
    reason="loaded libwirelog does not export the source inspection entry points",
)

needs_visit = pytest.mark.skipif(
    not has_source_visit_api(),
    reason="loaded libwirelog does not export the source visit entry points",
)

EASY_SRC = """\
.decl edge(a: symbol, b: symbol)
.decl reach(a: symbol, b: symbol)
reach(X, Y) :- edge(X, Y).
reach(X, Z) :- reach(X, Y), edge(Y, Z).
.decl num(a: int64, b: int64)
.decl inl(a: symbol)
inl("inline").
.decl __hidden(a: int64)
"""

BIG = 1_000


@pytest.fixture
def easy():
    s = EasySession(EASY_SRC)
    yield s
    s.close()


# --- source_count -----------------------------------------------------------


def test_count_duplicates_and_removal(easy):
    easy.insert("num", [1, 2])
    easy.insert("num", [1, 2])
    easy.insert("num", [3, 4])
    assert easy.source_count("num", [1, 2], max_rows=BIG) == 2
    assert easy.source_count("num", (3, 4), max_rows=BIG) == 1
    assert easy.source_count("num", [9, 9], max_rows=BIG) == 0
    easy.remove("num", [1, 2])
    assert easy.source_count("num", [1, 2], max_rows=BIG) == 1


def test_count_symbols(easy):
    easy.insert("edge", ["a", "b"])
    assert easy.source_count("edge", ["a", "b"], max_rows=BIG) == 1
    assert easy.source_count("edge", ["b", "a"], max_rows=BIG) == 0


def test_count_ignores_derived_rows(easy):
    easy.insert("edge", ["a", "b"])
    easy.insert("edge", ["b", "c"])
    derived = {row for rel, row, diff in easy.step() if rel == "reach" and diff > 0}
    # reach(a, c) is derived, never host input.
    assert ("a", "c") in derived
    assert easy.source_count("reach", ["a", "c"], max_rows=BIG) == 0
    easy.insert("reach", ["a", "c"])
    assert easy.source_count("reach", ["a", "c"], max_rows=BIG) == 1


def test_count_work_limit(easy):
    for i in range(3):
        easy.insert("num", [i, i])
    with pytest.raises(SourceQueryWorkLimitError) as info:
        easy.source_count("num", [0, 0], max_rows=2)
    assert info.value.max_rows == 2
    assert info.value.visited == 0
    assert "source_count" in str(info.value)
    assert easy.source_count("num", [0, 0], max_rows=3) == 1


def test_count_zero_bound_on_empty_source(easy):
    assert easy.source_count("num", [1, 2], max_rows=0) == 0


def test_count_wrong_width_raises(easy):
    easy.insert("num", [1, 2])
    with pytest.raises(SourceQueryError) as info:
        easy.source_count("num", [1], max_rows=BIG)
    assert info.value.status == SourceQueryStatus.INVALID_ARGUMENT


def test_unknown_symbol_counts_zero_without_interning(easy):
    easy.insert("edge", ["a", "b"])
    assert easy.source_count("edge", ["ghost", "b"], max_rows=BIG) == 0
    # Asked of the C intern table (EasySession._intern is only a Python
    # cache that inspection never touches): still not interned.
    assert easy.lookup_symbol("ghost") is None


def test_unknown_symbol_still_validates_width(easy):
    # A failure is never absence: the short-circuit validates at the
    # width the caller passed, as C count would.
    easy.insert("edge", ["a", "b"])
    with pytest.raises(SourceQueryError) as info:
        easy.source_count("edge", ["ghost"], max_rows=BIG)
    assert info.value.status == SourceQueryStatus.INVALID_ARGUMENT


def test_unknown_symbol_still_validates_relation(easy):
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_count("nope", ["ghost"], max_rows=BIG)
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_count("__hidden", ["ghost"], max_rows=BIG)
    with pytest.raises(SourceQueryUnsupportedError):
        easy.source_count("inl", ["ghost"], max_rows=BIG)


def test_unknown_symbol_skips_other_lanes(easy):
    # Documented: once one symbol is unknown, no row can match, and the
    # other lanes are not sent to C.
    easy.insert("edge", ["a", "b"])
    assert easy.source_count("edge", ["ghost", 99_999], max_rows=BIG) == 0
    with pytest.raises(SourceQueryError) as info:
        easy.source_count("edge", ["a", 99_999], max_rows=BIG)
    assert info.value.status == SourceQueryStatus.INVALID_ARGUMENT


def test_str_on_int64_column_stands_for_its_future_id(easy):
    # Documented caveat: on an int64 column a str stands for its intern
    # id, as in insert(). Before interning the answer is 0 / False; once
    # the string is interned it is the answer for that id. No assumption
    # is made about which id the engine hands out.
    for i in range(50):
        easy.insert("num", [i, 0])
    assert easy.lookup_symbol("ghost-int") is None
    assert easy.source_count("num", ["ghost-int", 0], max_rows=BIG) == 0
    assert easy.source_key_exists("num", "ghost-int", max_rows=BIG) is False
    sid = easy.intern("ghost-int")
    # With the source unchanged, the str now answers exactly as its id.
    assert easy.source_count("num", ["ghost-int", 0], max_rows=BIG) == easy.source_count(
        "num", [sid, 0], max_rows=BIG
    )
    assert easy.source_key_exists("num", "ghost-int", max_rows=BIG) is easy.source_key_exists(
        "num", sid, max_rows=BIG
    )
    # And a row holding that id is found through the str.
    before = easy.source_count("num", [sid, 0], max_rows=BIG)
    easy.insert("num", [sid, 0])
    assert easy.source_count("num", ["ghost-int", 0], max_rows=BIG) == before + 1
    assert easy.source_key_exists("num", "ghost-int", max_rows=BIG) is True


def test_count_float_and_bool_encode_like_insert():
    with EasySession(".decl f(x: int64, y: int64)\n") as s:
        s.insert("f", [True, 0])
        assert s.source_count("f", [1, False], max_rows=BIG) == 1


# --- source_key_exists ------------------------------------------------------


def test_key_exists(easy):
    easy.insert("num", [1, 2])
    easy.insert("num", [3, 4])
    assert easy.source_key_exists("num", 3, max_rows=BIG) is True
    assert easy.source_key_exists("num", 2, max_rows=BIG) is False
    assert easy.source_key_exists("num", 99_999, max_rows=BIG) is False


def test_key_exists_true_early(easy):
    for i in range(5):
        easy.insert("num", [7, i])
    assert easy.source_key_exists("num", 7, max_rows=1) is True


def test_key_exists_false_needs_full_scan(easy):
    for i in range(3):
        easy.insert("num", [i, i])
    with pytest.raises(SourceQueryWorkLimitError) as info:
        easy.source_key_exists("num", 99, max_rows=2)
    assert "source_key_exists" in str(info.value)


def test_key_exists_symbols(easy):
    easy.insert("edge", ["a", "b"])
    assert easy.source_key_exists("edge", "a", max_rows=BIG) is True
    assert easy.source_key_exists("edge", "b", max_rows=BIG) is False
    assert easy.source_key_exists("edge", "ghost", max_rows=BIG) is False
    # Checked in the C intern table, not the Python-side cache.
    assert easy.lookup_symbol("ghost") is None


def test_key_exists_unknown_symbol_still_validates(easy):
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_key_exists("nope", "ghost", max_rows=BIG)
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_key_exists("__hidden", "ghost", max_rows=BIG)
    with pytest.raises(SourceQueryUnsupportedError):
        easy.source_key_exists("inl", "ghost", max_rows=BIG)


def test_key_exists_schema_needed_only_on_miss(easy):
    easy.insert("num", [1, 2])
    easy._schema_program = None
    easy._schema_cache.clear()
    assert easy.source_key_exists("num", 1, max_rows=BIG) is True
    with pytest.raises(ExecError, match="schema"):
        easy.source_key_exists("edge", "ghost", max_rows=BIG)


# --- source_validate --------------------------------------------------------


def test_validate(easy):
    easy.source_validate("num")
    easy.source_validate("num", 2)
    easy.source_validate("edge")
    with pytest.raises(SourceQueryError) as info:
        easy.source_validate("num", 3)
    assert info.value.status == SourceQueryStatus.INVALID_ARGUMENT
    with pytest.raises(SourceQueryUnsupportedError):
        easy.source_validate("inl")
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_validate("nope")
    with pytest.raises(SourceQueryUnknownRelationError):
        easy.source_validate("__hidden")


def test_validate_float_relation_is_unsupported():
    with EasySession(".decl f(x: float)\n") as s:
        with pytest.raises(SourceQueryUnsupportedError):
            s.source_validate("f")
        with pytest.raises(SourceQueryUnsupportedError):
            s.source_count("f", [1.5], max_rows=BIG)


def test_validate_without_schema_needs_ncols(easy):
    easy._schema_program = None
    easy._schema_cache.clear()
    easy.source_validate("num", 2)
    with pytest.raises(ExecError, match="schema"):
        easy.source_validate("num")


@pytest.mark.parametrize(
    "bad,exc",
    [(0, ValueError), (-1, ValueError), (2**32, ValueError), (True, TypeError), ("2", TypeError)],
)
def test_validate_bad_ncols(easy, bad, exc):
    with pytest.raises(exc):
        easy.source_validate("num", bad)


# --- lookup_symbol ----------------------------------------------------------


def test_lookup_symbol(easy):
    assert easy.lookup_symbol("ghost") is None
    sid = easy.intern("ghost")
    assert easy.lookup_symbol("ghost") == sid


def test_lookup_reads_program_intern_before_build(easy):
    assert easy.lookup_symbol("inline") is not None
    assert easy._mode is _Mode.UNSET


@pytest.mark.parametrize(
    "bad,exc", [(b"x", TypeError), (1, TypeError), ("a\x00b", ValueError), ("\ud800", ValueError)]
)
def test_lookup_bad_text(easy, bad, exc):
    with pytest.raises(exc):
        easy.lookup_symbol(bad)


# --- shared behaviour -------------------------------------------------------


def test_unbuilt_session_answers_without_building(easy):
    assert easy.source_count("num", [1, 2], max_rows=BIG) == 0
    assert easy.source_key_exists("num", 1, max_rows=BIG) is False
    easy.source_validate("num")
    assert easy._mode is _Mode.UNSET


def test_inspection_commits_no_mode(easy):
    easy.insert("num", [1, 2])
    easy.source_count("num", [1, 2], max_rows=BIG)
    easy.source_key_exists("num", 1, max_rows=BIG)
    assert easy._mode is _Mode.UNSET


@pytest.mark.parametrize(
    "bad,exc",
    [(-1, ValueError), (2**64, ValueError), (True, TypeError), (1.5, TypeError), (None, TypeError)],
)
def test_bad_max_rows(easy, bad, exc):
    with pytest.raises(exc):
        easy.source_count("num", [1, 2], max_rows=bad)
    with pytest.raises(exc):
        easy.source_key_exists("num", 1, max_rows=bad)


@pytest.mark.parametrize(
    "row,exc",
    [
        ("ab", TypeError),
        (b"ab", TypeError),
        ([], ValueError),
        ([2**63, 0], ValueError),
        ([-(2**63) - 1, 0], ValueError),
        ([object(), 0], TypeError),
    ],
)
def test_bad_rows(easy, row, exc):
    with pytest.raises(exc):
        easy.source_count("num", row, max_rows=BIG)


def test_bad_keys(easy):
    with pytest.raises(ValueError):
        easy.source_key_exists("num", 2**63, max_rows=BIG)
    with pytest.raises(TypeError):
        easy.source_key_exists("num", object(), max_rows=BIG)


def test_nul_in_relation_is_rejected(easy):
    with pytest.raises(ValueError, match="NUL"):
        easy.source_count("num\x00x", [1, 2], max_rows=BIG)
    with pytest.raises(ValueError, match="NUL"):
        easy.source_validate("num\x00x", 2)


def test_closed_session_raises(easy):
    easy.close()
    with pytest.raises(ExecError, match="closed"):
        easy.source_count("num", [1, 2], max_rows=BIG)
    with pytest.raises(ExecError, match="closed"):
        easy.source_key_exists("num", 1, max_rows=BIG)
    with pytest.raises(ExecError, match="closed"):
        easy.source_validate("num")
    with pytest.raises(ExecError, match="closed"):
        easy.lookup_symbol("a")


def test_missing_symbols_raise_version_error(easy, monkeypatch):
    monkeypatch.setattr(session_mod, "has_source_inspection_api", lambda: False)
    calls = [
        lambda: easy.source_count("num", [1, 2], max_rows=BIG),
        lambda: easy.source_key_exists("num", 1, max_rows=BIG),
        lambda: easy.source_validate("num"),
        lambda: easy.lookup_symbol("a"),
    ]
    for call in calls:
        with pytest.raises(WirelogVersionError, match="0.72.0"):
            call()


_STATUSES = [int(s) for s in SourceQueryStatus if s != SourceQueryStatus.OK] + [42]


@pytest.mark.parametrize("status", _STATUSES)
def test_every_status_raises(easy, monkeypatch, status):
    for name in (
        "wirelog_easy_source_count",
        "wirelog_easy_source_key_exists",
        "wirelog_easy_source_validate",
        "wirelog_easy_lookup_symbol",
    ):
        monkeypatch.setattr(LIB, name, lambda *a, _s=status: _s, raising=False)
    calls = [
        lambda: easy.source_count("num", [1, 2], max_rows=BIG),
        lambda: easy.source_key_exists("num", 1, max_rows=BIG),
        lambda: easy.source_validate("num"),
        lambda: easy.lookup_symbol("a"),
    ]
    for call in calls:
        with pytest.raises(SourceQueryError) as info:
            call()
        assert int(info.value.status) == status


# --- inside a visit callback ------------------------------------------------

_EASY_CALLS = {
    "source_count": lambda s: s.source_count("num", [1, 1], max_rows=BIG),
    "source_key_exists": lambda s: s.source_key_exists("num", 1, max_rows=BIG),
    "source_validate": lambda s: s.source_validate("num"),
    "lookup_symbol": lambda s: s.lookup_symbol("a"),
}


@needs_visit
@pytest.mark.parametrize("name", sorted(_EASY_CALLS))
def test_inspection_inside_visit_is_refused(easy, name):
    easy.insert("num", [1, 1])
    caught: list[BaseException] = []

    def visit(_row):
        try:
            _EASY_CALLS[name](easy)
        except BaseException as exc:  # noqa: BLE001 -- recorded for the assert
            caught.append(exc)

    easy.source_visit("num", visit, max_rows=BIG)
    assert len(caught) == 1
    assert isinstance(caught[0], SourceQueryBusyError)
    assert name in str(caught[0])
    # Usable again once the visit returned.
    _EASY_CALLS[name](easy)


# --- advanced Session -------------------------------------------------------

ADV_SRC = """\
.decl n(a: symbol)
n("alice").
n("bob").
.decl e(a: symbol, b: int64)
.decl num(a: int64, b: int64)
.decl out(a: int64, b: int64)
out(X, Y) :- num(X, Y).
.decl __hidden(a: int64)
"""


@pytest.fixture
def adv():
    prog = Program.from_string(ADV_SRC)
    s = Session(prog)
    yield s
    s.close()
    prog.close()


def _id(session, text):
    ids = {row[0] for row in session.program.facts_raw("n")}
    sid = session.lookup_symbol(text)
    assert sid in ids
    return sid


def test_session_count_ints(adv):
    adv.insert("num", [[1, 2], [3, 4], [1, 2]])
    assert adv.source_count("num", [1, 2], max_rows=BIG) == 2
    assert adv.source_count("num", [9, 9], max_rows=BIG) == 0
    adv.remove("num", [[1, 2]])
    assert adv.source_count("num", [1, 2], max_rows=BIG) == 1


def test_session_count_ignores_derived_rows(adv):
    adv.insert("num", [[1, 2]])
    derived = {row for rel, row, diff in adv.step() if rel == "out" and diff > 0}
    assert (1, 2) in derived
    assert adv.source_count("out", [1, 2], max_rows=BIG) == 0


def test_session_lookup_reads_program_intern(adv):
    assert _id(adv, "alice") != _id(adv, "bob")
    assert adv.lookup_symbol("ghost") is None
    assert adv.lookup_symbol("ghost") is None


def test_session_str_and_id_probe_alike(adv):
    alice = _id(adv, "alice")
    adv.insert("e", [[alice, 7]])
    assert adv.source_count("e", [alice, 7], max_rows=BIG) == 1
    assert adv.source_count("e", ["alice", 7], max_rows=BIG) == 1
    assert adv.source_key_exists("e", "alice", max_rows=BIG) is True
    assert adv.source_key_exists("e", alice, max_rows=BIG) is True
    assert adv.source_key_exists("e", "bob", max_rows=BIG) is False


def test_session_unknown_symbol_is_absent(adv):
    alice = _id(adv, "alice")
    adv.insert("e", [[alice, 7]])
    assert adv.source_count("e", ["ghost", 7], max_rows=BIG) == 0
    assert adv.source_key_exists("e", "ghost", max_rows=BIG) is False
    assert adv.lookup_symbol("ghost") is None
    with pytest.raises(SourceQueryError) as info:
        adv.source_count("e", ["ghost"], max_rows=BIG)
    assert info.value.status == SourceQueryStatus.INVALID_ARGUMENT
    with pytest.raises(SourceQueryUnknownRelationError):
        adv.source_key_exists("nope", "ghost", max_rows=BIG)
    with pytest.raises(SourceQueryUnsupportedError):
        adv.source_count("n", ["ghost"], max_rows=BIG)


def test_session_uninterned_id_is_invalid(adv):
    with pytest.raises(SourceQueryError) as info:
        adv.source_count("e", [99_999, 7], max_rows=BIG)
    assert info.value.status == SourceQueryStatus.INVALID_ARGUMENT


def test_session_numpy_ints_are_accepted(adv):
    np = pytest.importorskip("numpy")
    adv.insert("num", [[1, 2]])
    assert adv.source_count("num", [np.int64(1), np.int32(2)], max_rows=BIG) == 1
    assert adv.source_key_exists("num", np.int64(1), max_rows=BIG) is True


@pytest.mark.parametrize("bad", [1.5, None, b"x", object()])
def test_session_rejects_non_int_values(adv, bad):
    with pytest.raises(TypeError):
        adv.source_count("num", [bad, 1], max_rows=BIG)
    with pytest.raises(TypeError):
        adv.source_key_exists("num", bad, max_rows=BIG)


def test_session_validate(adv):
    adv.source_validate("num")
    adv.source_validate("e", 2)
    with pytest.raises(SourceQueryError):
        adv.source_validate("num", 1)
    with pytest.raises(SourceQueryUnsupportedError):
        adv.source_validate("n")
    with pytest.raises(SourceQueryUnknownRelationError):
        adv.source_validate("nope")
    with pytest.raises(SourceQueryUnknownRelationError):
        adv.source_validate("__hidden")


def test_session_work_limit(adv):
    adv.insert("num", [[i, i] for i in range(3)])
    with pytest.raises(SourceQueryWorkLimitError):
        adv.source_count("num", [0, 0], max_rows=2)
    with pytest.raises(SourceQueryWorkLimitError):
        adv.source_key_exists("num", 99, max_rows=2)
    assert adv.source_key_exists("num", 0, max_rows=BIG) is True


def test_session_inspection_commits_no_mode():
    with Program.from_string(ADV_SRC) as prog, Session(prog) as s:
        assert s.source_count("num", [1, 2], max_rows=BIG) == 0
        s.source_validate("num")
        assert s._mode is _Mode.UNSET


def test_session_closed_and_version(adv, monkeypatch):
    monkeypatch.setattr(session_mod, "has_source_inspection_api", lambda: False)
    with pytest.raises(WirelogVersionError, match="0.72.0"):
        adv.source_count("num", [1, 2], max_rows=BIG)
    with pytest.raises(WirelogVersionError, match="Session.lookup_symbol"):
        adv.lookup_symbol("a")
    monkeypatch.undo()
    adv.close()
    with pytest.raises(ExecError, match="closed"):
        adv.source_validate("num")
    with pytest.raises(ExecError, match="closed"):
        adv.lookup_symbol("a")


@pytest.mark.parametrize("status", _STATUSES)
def test_session_every_status_raises(adv, monkeypatch, status):
    for name in (
        "wirelog_session_source_count",
        "wirelog_session_source_key_exists",
        "wirelog_session_source_validate",
        "wirelog_session_lookup_symbol",
    ):
        monkeypatch.setattr(LIB, name, lambda *a, _s=status: _s, raising=False)
    calls = [
        lambda: adv.source_count("num", [1, 2], max_rows=BIG),
        lambda: adv.source_key_exists("num", 1, max_rows=BIG),
        lambda: adv.source_validate("num"),
        lambda: adv.lookup_symbol("a"),
    ]
    for call in calls:
        with pytest.raises(SourceQueryError) as info:
            call()
        assert int(info.value.status) == status


_ADV_CALLS = {
    "source_count": lambda s: s.source_count("num", [1, 1], max_rows=BIG),
    "source_key_exists": lambda s: s.source_key_exists("num", 1, max_rows=BIG),
    "source_validate": lambda s: s.source_validate("num"),
    "lookup_symbol": lambda s: s.lookup_symbol("alice"),
}


@needs_visit
@pytest.mark.parametrize("name", sorted(_ADV_CALLS))
def test_session_inspection_inside_visit_is_refused(adv, name):
    adv.insert("num", [[1, 1]])
    caught: list[BaseException] = []

    def visit(_row):
        try:
            _ADV_CALLS[name](adv)
        except BaseException as exc:  # noqa: BLE001 -- recorded for the assert
            caught.append(exc)

    adv.source_visit("num", visit, max_rows=BIG)
    assert len(caught) == 1
    assert isinstance(caught[0], SourceQueryBusyError)
    assert f"Session.{name}" in str(caught[0])
    _ADV_CALLS[name](adv)


# --- zero-width relations (#209) --------------------------------------------

ZERO_SRC = """\
.decl z()
.decl num(a: int64, b: int64)
"""


@pytest.fixture(params=["easy", "session"])
def zero(request):
    if request.param == "easy":
        s = EasySession(ZERO_SRC)
        yield s
        s.close()
    else:
        prog = Program.from_string(ZERO_SRC)
        s = Session(prog)
        yield s
        s.close()
        prog.close()


def test_zero_width_validate_is_unsupported(zero):
    with pytest.raises(SourceQueryUnsupportedError) as info:
        zero.source_validate("z")
    assert info.value.status is SourceQueryStatus.UNSUPPORTED
    assert info.value.relation == "z"
    # An explicit width of 0 is a caller error caught before C.
    with pytest.raises(ValueError):
        zero.source_validate("z", ncols=0)


def test_zero_width_key_exists_is_unsupported(zero):
    with pytest.raises(SourceQueryUnsupportedError):
        zero.source_key_exists("z", 1, max_rows=BIG)
    with pytest.raises(SourceQueryUnsupportedError):
        zero.source_key_exists("z", "never-interned", max_rows=BIG)


def test_zero_width_count_is_unsupported_and_empty_row_is_rejected(zero):
    for row in ((1,), ("x",), (1, 2)):
        with pytest.raises(SourceQueryUnsupportedError) as info:
            zero.source_count("z", row, max_rows=BIG)
        assert info.value.status is SourceQueryStatus.UNSUPPORTED
    # The empty row, the only one matching the declared width, cannot be
    # sent to wirelog at all.
    with pytest.raises(ValueError):
        zero.source_count("z", (), max_rows=BIG)


# --- lookup failures while encoding a row (#215) ----------------------------


@pytest.fixture(params=["easy", "session"])
def either(request):
    if request.param == "easy":
        s = EasySession(EASY_SRC)
        yield s, "wirelog_easy_"
        s.close()
    else:
        prog = Program.from_string(ADV_SRC)
        s = Session(prog)
        yield s, "wirelog_session_"
        s.close()
        prog.close()


def _status_name(status):
    try:
        return SourceQueryStatus(status).name
    except ValueError:
        return f"status {status}"


def _patch_lookup(monkeypatch, prefix, statuses):
    """Make `*_lookup_symbol` return `statuses` in turn (last one repeats).

    Only the lookup is patched: a call that skipped the lookup would reach
    the real count / key_exists entry points and not raise.
    """
    seen = []

    def fake(handle, text_b, out_id, found):
        seen.append(text_b)
        return statuses[min(len(seen) - 1, len(statuses) - 1)]

    monkeypatch.setattr(LIB, prefix + "lookup_symbol", fake)
    return seen


_PROBES = {
    "source_count": lambda s: s.source_count("num", ["alice", 2], max_rows=BIG),
    "source_key_exists": lambda s: s.source_key_exists("num", "alice", max_rows=BIG),
}


@pytest.mark.parametrize("op", sorted(_PROBES))
@pytest.mark.parametrize("status", _STATUSES)
def test_lookup_failure_names_the_calling_operation(either, monkeypatch, op, status):
    session, prefix = either
    _patch_lookup(monkeypatch, prefix, [status])
    with pytest.raises(SourceQueryError) as info:
        _PROBES[op](session)
    exc = info.value
    assert int(exc.status) == status
    assert exc.relation == "num"
    assert exc.max_rows == BIG
    assert exc.visited == 0
    assert str(exc).startswith(f"{op} on 'num' failed: {_status_name(status)}")
    assert str(exc).endswith("(while looking up symbol 'alice')")


@pytest.mark.parametrize("status", _STATUSES)
def test_direct_lookup_failure_is_unchanged(either, monkeypatch, status):
    session, prefix = either
    _patch_lookup(monkeypatch, prefix, [status])
    with pytest.raises(SourceQueryError) as info:
        session.lookup_symbol("alice")
    # Byte-for-byte what a direct lookup failure said before #215
    # (WORK_LIMIT keeps its existing max_rows note).
    expected = f"lookup_symbol failed: {_status_name(status)}"
    if status == int(SourceQueryStatus.WORK_LIMIT):
        expected += " (max_rows=None; call again with a larger bound)"
    assert str(info.value) == expected
    assert info.value.relation == ""
    assert info.value.max_rows is None


def test_lookup_failure_names_the_failing_value(either, monkeypatch):
    session, prefix = either
    ok, busy = int(SourceQueryStatus.OK), int(SourceQueryStatus.BUSY)
    seen = _patch_lookup(monkeypatch, prefix, [ok, busy])
    with pytest.raises(SourceQueryBusyError) as info:
        session.source_count("num", ["alice", "bob"], max_rows=BIG)
    assert seen == [b"alice", b"bob"]
    assert "'bob'" in str(info.value)
    assert "'alice'" not in str(info.value)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("a" * 32, repr("a" * 32)),
        ("a" * 100, repr("a" * 32) + "..."),
        # The cut happens before repr, so an escape is never split.
        ("a" * 31 + "\x7f" + "b" * 10, repr("a" * 31 + "\x7f") + "..."),
    ],
)
def test_lookup_failure_truncates_long_symbols(either, monkeypatch, text, shown):
    session, prefix = either
    _patch_lookup(monkeypatch, prefix, [int(SourceQueryStatus.BUSY)])
    with pytest.raises(SourceQueryBusyError) as info:
        session.source_key_exists("num", text, max_rows=BIG)
    assert str(info.value).endswith(f"(while looking up symbol {shown})")


# --- the unknown-symbol short-circuit names the calling operation (#215) ----

_SHORT_CIRCUIT = {
    # A str the session never interned skips the C query and only
    # validates the relation; a failure there is still this call's.
    "source_count": lambda s, rel: s.source_count(rel, ["never-interned"], max_rows=BIG),
    "source_key_exists": lambda s, rel: s.source_key_exists(rel, "never-interned", max_rows=BIG),
}


@pytest.mark.parametrize("op", sorted(_SHORT_CIRCUIT))
def test_short_circuit_unknown_relation_names_the_call(either, op):
    session, _prefix = either
    with pytest.raises(SourceQueryUnknownRelationError) as info:
        _SHORT_CIRCUIT[op](session, "nope")
    assert str(info.value) == f"{op} on 'nope' failed: UNKNOWN_RELATION"
    assert (info.value.relation, info.value.max_rows) == ("nope", BIG)


def test_short_circuit_wrong_width_names_the_call(either):
    session, _prefix = either
    with pytest.raises(SourceQueryError) as info:
        session.source_count("num", ["never-interned"], max_rows=BIG)
    assert info.value.status is SourceQueryStatus.INVALID_ARGUMENT
    assert str(info.value) == "source_count on 'num' failed: INVALID_ARGUMENT"
    assert info.value.max_rows == BIG


def test_direct_validate_failure_is_unchanged(either):
    session, _prefix = either
    with pytest.raises(SourceQueryUnknownRelationError) as info:
        session.source_validate("nope", ncols=1)
    assert str(info.value) == "source_validate on 'nope' failed: UNKNOWN_RELATION"
    assert info.value.max_rows is None
