# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Budget refusals and iteration limits raised through the real library (#256)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

from pyrewire import (
    BatchProgram,
    EasySession,
    IterationLimitError,
    WirelogMemoryError,
)
from pyrewire._ffi._enums import ErrorCode

# The smallest budget wirelog accepts. A smaller value is invalid
# configuration and fails session creation with WIRELOG_ERR_EXEC.
_MIN_BUDGET = str(256 * 1024 * 1024)


def _run_child(code: str, budget: str) -> subprocess.CompletedProcess[str]:
    """Run `code` in a new interpreter with `WIRELOG_MEMORY_BUDGET` set.

    wirelog reads the variable with the C runtime's getenv when a session
    is created, so it is set before the child starts rather than through
    `os.environ` in this process.
    """
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        env={**os.environ, "WIRELOG_MEMORY_BUDGET": budget},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_a_budget_refusal_raises_memory_budget_error():
    # A 2000 x 2000 cross product is refused under the smallest budget;
    # 100 x 100 is admitted, which shows the cap tracks demand.
    proc = _run_child(
        """
        from pyrewire import (
            BatchProgram, EasySession, MemoryBudgetError, Program, Session,
            WirelogMemoryError,
        )
        from pyrewire._ffi._enums import ErrorCode

        SRC = (
            ".decl n(x: int64)\\n"
            ".decl p(x: int64, y: int64)\\n"
            "p(X, Y) :- n(X), n(Y).\\n"
        )

        def refused(run):
            try:
                run()
            except MemoryBudgetError as exc:
                assert type(exc) is MemoryBudgetError, type(exc)
                assert isinstance(exc, WirelogMemoryError)
                assert exc.code == ErrorCode.MEMORY_BUDGET
                return type(exc).__name__
            raise AssertionError("no MemoryBudgetError")

        def easy(n):
            with EasySession(SRC) as s:
                for i in range(n):
                    s.insert("n", (i,))
                return len(s.snapshot("p"))

        def batch(n):
            facts = "".join(f"n({i}).\\n" for i in range(n))
            with BatchProgram.from_string(SRC + facts) as b:
                return b.evaluate().cardinality("p")

        def session(n):
            with Program.from_string(SRC) as prog, Session(prog) as s:
                s.insert("n", [(i,) for i in range(n)])
                return len(s.step())

        def held_results():
            # Results count against their program's budget until closed.
            facts = "".join(f"n({i}).\\n" for i in range(900))
            held = []
            with BatchProgram.from_string(SRC + facts) as b:
                try:
                    for _ in range(50):
                        held.append(b.evaluate())
                except MemoryBudgetError:
                    pass
                assert 0 < len(held) < 50, len(held)
                for r in held:
                    r.close()
                with b.evaluate() as r:
                    return r.cardinality("p")

        assert easy(100) == 10000
        for run in (easy, batch, session):
            print(run.__name__, refused(lambda: run(2000)))
        print("held", held_results())
        print("done")
        """,
        _MIN_BUDGET,
    )
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[-1] == "done"
    for name in ("easy", "batch", "session"):
        assert f"{name} MemoryBudgetError" in lines
    assert "held 810000" in lines


def test_a_budget_below_the_minimum_is_an_invalid_configuration():
    proc = _run_child(
        """
        from pyrewire import EasySession, ExecError, MemoryBudgetError

        SRC = ".decl n(x: int64)\\n"

        def kind(run):
            try:
                run()
            except MemoryBudgetError:
                return "budget"
            except ExecError:
                return "exec"
            return "ok"

        # An eager session is created at once; a default one on first use.
        print(kind(lambda: EasySession(SRC, eager_build=True)))
        lazy = EasySession(SRC)
        print(kind(lambda: lazy.snapshot("n")))
        """,
        "1",
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.split() == ["exec", "exec"]


# The fixed iteration cap is about 32768 rounds; this rule needs far more.
_UNBOUNDED = ".decl r(x: int64)\nr(0).\nr(Y) :- r(X), Y = X + 1, X < 1000000.\n"


def _evaluate() -> None:
    with BatchProgram.from_string(_UNBOUNDED) as b:
        b.evaluate()


def _snapshot() -> None:
    with EasySession(_UNBOUNDED) as s:
        s.snapshot("r")


def _step() -> None:
    with EasySession(_UNBOUNDED) as s:
        s.step()


@pytest.mark.parametrize("run", [_evaluate, _snapshot, _step], ids=lambda f: f.__name__[1:])
def test_reaching_the_iteration_limit_raises_iteration_limit_error(run):
    with pytest.raises(IterationLimitError) as exc:
        run()
    assert type(exc.value) is IterationLimitError
    assert not isinstance(exc.value, WirelogMemoryError)
    assert exc.value.code == ErrorCode.ITERATION_LIMIT


_PENDING = (
    ".decl e(x: int64)\n"
    ".decl r(x: int64)\n"
    "r(X) :- e(X).\n"
    "r(Y) :- r(X), Y = X + 1, X < 1000000.\n"
)


@pytest.mark.parametrize("call", ["snapshot", "step"])
def test_input_stays_pending_after_the_iteration_limit(call):
    """Calling again reaches the limit again; removing the input fixes it."""
    with EasySession(_PENDING) as s:
        run = (lambda: s.snapshot("r")) if call == "snapshot" else s.step
        s.insert("e", (0,))
        with pytest.raises(IterationLimitError):
            run()
        with pytest.raises(IterationLimitError):
            run()
        s.remove("e", (0,))
        assert run() == []
        # A start close to the bound converges.
        s.insert("e", (999990,))
        out = run()
        assert len(out) == 11


def test_a_capped_step_gives_up_the_delta_baseline():
    """After a capped step, the next completing step reports no delta."""
    with EasySession(_PENDING) as s:
        s.insert("e", (999990,))
        assert len(s.step()) == 11
        s.insert("e", (0,))
        with pytest.raises(IterationLimitError):
            s.step()
        s.remove("e", (0,))
        s.insert("e", (999980,))
        # The model grew by 10 rows, but this step reports nothing.
        assert s.step() == []
        # Later steps report changes from the new model.
        s.insert("e", (999970,))
        assert len(s.step()) == 10
