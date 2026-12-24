# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Shared test configuration.

A test marked `own_process` runs in a new Python process, so that whatever
it leaves allocated goes away with that process (#250). The interrupt tests
that stop a free at every bytecode leak a session or an executor each time
the signal lands inside its owner, which is how `_owned.py` refuses to free
in the wrong order. Each one reserves about 128 MB, which Windows commits;
in one process they added up to about 30 GB and exhausted the commit limit
of the Windows runners, so later tests failed to start subprocesses.

The parent still collects the test and sets up its fixtures, then runs only
its node ID in the child, with coverage measured there if it is measured in
the parent.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

# Set in the child, so that it runs the test instead of starting another child.
OWN_PROCESS_ENV = "PYREWIRE_TEST_IN_OWN_PROCESS"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "own_process: run the test in a new Python process, so what it leaks dies with it",
    )


def _has_pytest_cov(config: pytest.Config) -> bool:
    # pytest-cov is a dev extra; without it, `--no-cov` is an unknown option.
    return config.pluginmanager.hasplugin("pytest_cov")


def _measures_coverage(config: pytest.Config) -> bool:
    return (
        _has_pytest_cov(config)
        and bool(config.getoption("cov_source", None))
        and not config.getoption("no_cov", False)
    )


def _child_command(item: pytest.Function) -> list[str]:
    pytest_args = ["-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts="]
    if _has_pytest_cov(item.config):
        pytest_args.append("--no-cov")
    pytest_args.append(item.nodeid)
    if not _measures_coverage(item.config):
        return [sys.executable, *pytest_args]
    # Parallel data files next to the parent's, which pytest-cov combines.
    sources = [f"--source={s}" for s in item.config.getoption("cov_source")]
    return [sys.executable, "-m", "coverage", "run", "--parallel-mode", *sources, *pytest_args]


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> bool | None:
    if pyfuncitem.get_closest_marker("own_process") is None or os.environ.get(OWN_PROCESS_ENV):
        return None
    child = subprocess.run(
        _child_command(pyfuncitem),
        cwd=pyfuncitem.config.rootpath,
        env={**os.environ, OWN_PROCESS_ENV: "1"},
        capture_output=True,
        text=True,
    )
    if child.returncode != 0:
        pytest.fail(
            f"{pyfuncitem.nodeid} failed in its own process "
            f"(exit code {child.returncode}):\n{child.stdout}\n{child.stderr}",
            pytrace=False,
        )
    return True
