# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""The `own_process` marker of `tests/conftest.py` (#250)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

OWN_PROCESS_ENV = "PYREWIRE_TEST_IN_OWN_PROCESS"
CONFTEST = Path(__file__).with_name("conftest.py")


@pytest.mark.own_process
def test_a_marked_test_runs_in_a_child_process():
    assert os.environ.get(OWN_PROCESS_ENV) == "1"


def test_an_unmarked_test_runs_in_the_pytest_process():
    assert OWN_PROCESS_ENV not in os.environ


def _run(pytester: pytest.Pytester, body: str) -> pytest.RunResult:
    pytester.makeconftest(CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(test_inner=body)
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-o", "addopts=")


def test_a_failure_in_the_child_fails_the_test(pytester):
    result = _run(
        pytester,
        "import pytest\n\n"
        "@pytest.mark.own_process\n"
        "def test_fails():\n"
        "    assert 1 == 2, 'from the child'\n",
    )
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*failed in its own process*", "*from the child*"])


def test_a_crash_in_the_child_fails_the_test(pytester):
    result = _run(
        pytester,
        "import os\nimport pytest\n\n"
        "@pytest.mark.own_process\n"
        "def test_crashes():\n"
        "    os._exit(3)\n",
    )
    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(["*failed in its own process (exit code 3)*"])


def test_each_parametrization_runs_alone(pytester):
    result = _run(
        pytester,
        "import os\nimport pytest\n\n"
        "SEEN = []\n\n"
        "@pytest.mark.own_process\n"
        "@pytest.mark.parametrize('n', [1, 2])\n"
        "def test_one(n):\n"
        "    SEEN.append(n)\n"
        "    assert SEEN == [n]\n",
    )
    result.assert_outcomes(passed=2)


def test_a_marked_test_runs_without_pytest_cov(pytester, monkeypatch):
    """`--no-cov` only exists with pytest-cov, which is a dev extra.

    Disabling plugin autoload keeps pytest-cov out of the child too, as if it
    were not installed.
    """
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    pytester.makeconftest(CONFTEST.read_text(encoding="utf-8"))
    pytester.makepyfile(
        test_inner="import pytest\n\n@pytest.mark.own_process\ndef test_passes():\n    pass\n"
    )
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-o", "addopts=")
    result.assert_outcomes(passed=1)
