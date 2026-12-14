# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Ask targeted questions about a relation's host source (#208).

`source_visit` (see `source_visit.py`) walks every host source row.
The inspection calls answer narrower questions without a callback:

- `source_count(relation, row, max_rows=...)`: how many times the host
  inserted `row` (and has not removed it).
- `source_key_exists(relation, key, max_rows=...)`: whether any host
  row has `key` in its first column.
- `source_validate(relation, ncols=None)`: whether the relation can be
  inspected at all, without reading a row.
- `lookup_symbol(text)`: the intern id of `text`, or None, *without*
  interning it.

Like `source_visit`, they never evaluate and never report rows that
rules derived. This example shows:

1. A row inserted twice counts 2; a row that only rules derived counts 0.
2. `source_key_exists` is True for a present key, and False only after a
   full scan of the source.
3. `source_validate` succeeds for a host relation and raises
   `SourceQueryUnsupportedError` for one with inline facts in the program.
4. Proving absence without interning: `source_validate` succeeds and
   `lookup_symbol` returns None, so no host row can hold that symbol.
   Asking `source_count` about it does not intern it either: the second
   `lookup_symbol` still returns None. (`intern` would have returned a
   fresh id instead, and the intern table would have grown.)
5. The same calls through `AsyncEasySession`.

Requires wirelog 0.72.0 or newer; older engines raise
`WirelogVersionError`.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pyrewire import EasySession, SourceQueryUnsupportedError
from pyrewire.asyncio_session import AsyncEasySession

SRC = """
.decl edge(a: symbol, b: symbol)
.decl reach(a: symbol, b: symbol)
reach(X, Y) :- edge(X, Y).
reach(X, Z) :- reach(X, Y), edge(Y, Z).
.decl color(name: symbol)
color("red").
color("green").
"""

EDGES = [("a", "b"), ("b", "c"), ("c", "d")]

# Counting and a negative key answer need the whole source, so the
# bound must cover it; pick one that matches what you can afford to scan.
MAX_ROWS = 1_000


async def _async_count() -> int:
    async with AsyncEasySession(SRC) as s:
        await s.insert("edge", ["a", "b"])
        await s.insert("edge", ["a", "b"])
        return await s.source_count("edge", ["a", "b"], max_rows=MAX_ROWS)


def run() -> dict[str, Any]:
    with EasySession(SRC) as s:
        for edge in EDGES:
            s.insert("edge", list(edge))
        s.insert("edge", ["a", "b"])  # the same row a second time

        # 1. Host source counts, and what the rules derived.
        derived = {row for rel, row, diff in s.step() if rel == "reach" and diff > 0}
        duplicate_count = s.source_count("edge", ["a", "b"], max_rows=MAX_ROWS)
        derived_only_count = s.source_count("reach", ["a", "d"], max_rows=MAX_ROWS)

        # 2. First-column presence.
        key_present = s.source_key_exists("edge", "b", max_rows=MAX_ROWS)
        key_absent = s.source_key_exists("edge", "d", max_rows=MAX_ROWS)

        # 3. Validation without reading rows.
        s.source_validate("edge")
        try:
            s.source_validate("color")
            inline_relation_error = None
        except SourceQueryUnsupportedError as exc:
            inline_relation_error = type(exc).__name__

        # 4. Absence without interning.
        s.source_validate("edge")
        before = s.lookup_symbol("zebra")
        zebra_count = s.source_count("edge", ["zebra", "a"], max_rows=MAX_ROWS)
        after = s.lookup_symbol("zebra")

    return {
        "reach_a_d_derived": ("a", "d") in derived,
        "duplicate_count": duplicate_count,
        "derived_only_count": derived_only_count,
        "key_present": key_present,
        "key_absent": key_absent,
        "inline_relation_error": inline_relation_error,
        "zebra_before": before,
        "zebra_count": zebra_count,
        "zebra_after": after,
        "async_count": asyncio.run(_async_count()),
    }


if __name__ == "__main__":
    for key, value in run().items():
        print(f"{key}: {value}")
