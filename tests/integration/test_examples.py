# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Run every ported example and assert the result is well-formed (#35).

We don't pin specific row contents because some examples include
floats / aggregates whose representations may shift with wirelog
upgrades. Instead each entry declares a minimum cardinality and
required key — enough to catch a silent regression to "0 rows", but
loose enough to survive cosmetic upstream changes.
"""

from __future__ import annotations

import importlib
import math
import sys
from pathlib import Path
from typing import Any

import pytest

_EXAMPLES_DIR = Path(__file__).resolve().parent.parent.parent / "examples"


def _examples_available() -> bool:
    return _EXAMPLES_DIR.is_dir() and any(_EXAMPLES_DIR.glob("*.py"))


pytestmark = pytest.mark.skipif(
    not _examples_available(),
    reason="examples/ directory not populated",
)


def _import_example(name: str) -> Any:
    if str(_EXAMPLES_DIR.parent) not in sys.path:
        sys.path.insert(0, str(_EXAMPLES_DIR.parent))
    return importlib.import_module(f"examples.{name}")


@pytest.mark.parametrize(
    "module_name,expected_relation,min_rows",
    [
        ("01_simple", "ancestor", 1),
        ("02_reachability", "reach", 1),
        ("03_bitwise", "result", 1),
        ("04_hash_functions", "unique_record", 4),
        ("05_crc32_checksum", "frame_crc", 6),
        ("06_timestamp_lww", "latest", 1),
        ("07_multi_source_analysis", "integrated", 10),
        ("12_batch_vs_session", "batch_reach", 1),
        ("csv_adapter_reachability", "reach", 6),
    ],
)
def test_example_returns_nonempty_relation(
    module_name: str, expected_relation: str, min_rows: int
) -> None:
    mod = _import_example(module_name)
    assert hasattr(mod, "run"), f"{module_name} missing run() entry point"
    out = mod.run()
    assert isinstance(out, dict), f"{module_name}.run() must return a dict"
    assert (
        expected_relation in out
    ), f"{module_name}.run() did not return relation {expected_relation!r}"
    rows = out[expected_relation]
    assert isinstance(rows, list)
    assert len(rows) >= min_rows, (
        f"{module_name}.run()[{expected_relation!r}] returned only "
        f"{len(rows)} rows; expected at least {min_rows}"
    )


def test_hash_functions_example_validates_stored_checksums() -> None:
    mod = _import_example("04_hash_functions")
    out = mod.run()
    assert set(out["valid_record"]) == {
        (1, "alice"),
        (2, "bob"),
        (3, "carol"),
        (4, "alice_dup"),
        (6, "bob_dup"),
    }
    assert set(out["corrupted_record"]) == {(5, "dave", 1234567890123456789, -8213464378072455284)}


def test_crc32_checksum_example_partitions_frames_by_stored_checksum() -> None:
    """`crc32_ethernet()` agrees with the stored CRCs from wirelog 0.54.0 on.

    Through wirelog 0.53.0 the built-in computed a checksum that matched no
    stored value, so every frame landed in `corrupt_frame` and this test
    pinned that as "current main head behavior". The expectations below are
    wirelog's own golden output for `examples/05-crc32-checksum`, which
    became a checked example in 0.54.0.
    """
    if _wirelog_ver() < (0, 54, 0):
        pytest.skip("crc32_ethernet() matches its stored checksums from wirelog 0.54.0 on")

    mod = _import_example("05_crc32_checksum")
    out = mod.run()
    assert set(out["valid_frame"]) == {
        ("F001", "DEADBEEF0102030405060708", 3838819244),
        ("F002", "CAFEBABE0A0B0C0D0E0F1011", 250819451),
        ("F003", "AABBCCDD1213141516171819", 1661565857),
        ("F005", "FFEEDDCCBBAA998877665544", 2259087609),
    }
    assert set(out["corrupt_frame"]) == {
        ("F004", 9999999999, 2056678491),
        ("F006", 1234567890, 1992588221),
    }


def test_arithmetic_operations_example_matches_wirelog_golden_output() -> None:
    """Golden output for wirelog `examples/14-arithmetic-operations`.

    Arithmetic in a rule head and the `float` column `average()` needs
    both arrived in wirelog 0.60.0; the whole program is a parse error
    on 0.54.0 and older, so the example is skipped there rather than
    partially run.
    """
    if _wirelog_ver() < (0, 60, 0):
        pytest.skip("arithmetic heads and float columns need wirelog 0.60.0 or newer")

    mod = _import_example("14_arithmetic_operations")
    out = mod.run()

    if _wirelog_ver() >= (0, 61, 0):
        assert out["result"] == [
            ("negative", -12, -22, -85, -3, -2, -7),
            ("positive", 22, 12, 85, 3, 2, 27),
            ("precedence", 11, 5, 24, 2, 2, 14),
        ]
    else:
        assert out["result"] == [
            ("negative", -12, -22, -85, -3, -2, -24),
            ("positive", 22, 12, 85, 3, 2, 44),
            ("precedence", 11, 5, 24, 2, 2, 22),
        ]
    assert out["minimum"] == [(-17,)]
    assert out["maximum"] == [(17,)]
    assert out["average_value"] == [(2.5,)]
    assert out["sample_count"] == [(3,)]

    # `-0.0` and `+0.0` canonicalize to one row carrying `+0.0`.
    assert len(out["zero_observed"]) == 1
    (zero,) = out["zero_observed"][0]
    assert zero == 0.0
    assert math.copysign(1.0, zero) > 0


def _wirelog_ver() -> tuple[int, ...]:
    try:
        import pyrewire

        return tuple(int(p) for p in pyrewire.wirelog_version().split("."))
    except Exception:  # noqa: BLE001
        return (0, 0, 0)


_STEP_EXAMPLES_SKIPIF = pytest.mark.skipif(
    _wirelog_ver() <= (0, 41, 0),
    reason=(
        "step()/snapshot example ports need wirelog > 0.41.0 (wirelog#852); "
        "older libwirelog returns empty delta lists. Tracked in wirelog#859."
    ),
)


@_STEP_EXAMPLES_SKIPIF
@pytest.mark.parametrize(
    "module_name,expected_key,min_rows",
    [
        ("08_delta_queries", "step_deltas", 5),
        ("10_recursive_under_update", "phase1_insert_chain", 6),
        ("11_time_evolution", "epoch1_errors_emerge", 2),
        ("12_snapshot_vs_delta", "snapshot_rows", 5),
    ],
)
def test_step_example_returns_nonempty_relation(
    module_name: str, expected_key: str, min_rows: int
) -> None:
    mod = _import_example(module_name)
    assert hasattr(mod, "run"), f"{module_name} missing run() entry point"
    out = mod.run()
    assert isinstance(out, dict), f"{module_name}.run() must return a dict"
    assert expected_key in out, f"{module_name}.run() did not return key {expected_key!r}"
    rows = out[expected_key]
    assert isinstance(rows, list)
    assert len(rows) >= min_rows, (
        f"{module_name}.run()[{expected_key!r}] returned only "
        f"{len(rows)} rows; expected at least {min_rows}"
    )


def test_source_visit_example_separates_host_source_from_model() -> None:
    """`examples/source_visit.py` (#205) needs wirelog >= 0.73.0.

    Gated on the exported symbols rather than the version string, so a
    dev-suffixed engine still runs it.
    """
    from pyrewire._ffi._source import has_source_visit_api

    if not has_source_visit_api():
        pytest.skip("source visit needs wirelog 0.73.0 or newer")

    mod = _import_example("source_visit")
    out = mod.run()
    # Host source of the rule head: only the row the host inserted.
    assert out["host_reach"] == [("x", "y")]
    # The model also holds rows the rules derived.
    assert {("a", "b"), ("b", "c"), ("a", "c"), ("x", "y")} <= set(out["derived_reach"])
    assert set(out["edge_rows"]) == {("a", "b"), ("b", "c"), ("c", "d"), ("d", "e")}
    assert out["first_match"] in {("b", "c"), ("c", "d"), ("d", "e")}
    assert out["early_stop_complete"] is False
    assert out["work_limit_visited"] == 2
    assert out["refused_mutation"] == "SourceQueryBusyError"
    # 6. The async proxy: one callback on the worker thread, early stop,
    # re-entry refused, and writes accepted again afterwards.
    assert out["async_visited"] == 1
    assert out["async_complete"] is False
    assert out["async_on_worker"] is True
    assert out["async_refused_reentry"] == "SourceQueryBusyError"
    assert out["async_rows_after"] == len(out["edge_rows"]) + 1


def test_source_inspection_example_counts_without_interning() -> None:
    """`examples/source_inspection.py` (#208) needs wirelog >= 0.72.0."""
    from pyrewire._ffi._source import has_source_inspection_api

    if not has_source_inspection_api():
        pytest.skip("source inspection needs wirelog 0.72.0 or newer")

    mod = _import_example("source_inspection")
    out = mod.run()
    assert out["reach_a_d_derived"] is True
    assert out["duplicate_count"] == 2
    assert out["derived_only_count"] == 0
    assert out["key_present"] is True
    assert out["key_absent"] is False
    assert out["inline_relation_error"] == "SourceQueryUnsupportedError"
    assert out["zebra_before"] is None
    assert out["zebra_count"] == 0
    assert out["zebra_after"] is None
    assert out["async_count"] == 2
