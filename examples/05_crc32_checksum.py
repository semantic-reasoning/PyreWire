# SPDX-License-Identifier: Apache-2.0 OR GPL-3.0-or-later
"""Port of wirelog `examples/05-crc32-checksum` to PyreWire.

Demonstrates wirelog's `crc32_ethernet()` built-in by validating frame
payload checksums. The upstream example loads `frames.csv`; this port
keeps the same rows inline so the script is self-contained.
"""

from __future__ import annotations

from pyrewire import BatchProgram

SRC = """
.decl frame(frame_id: symbol, payload: symbol, stored_crc32: int64)
frame("F001", "DEADBEEF0102030405060708", 3838819244).
frame("F002", "CAFEBABE0A0B0C0D0E0F1011", 250819451).
frame("F003", "AABBCCDD1213141516171819", 1661565857).
frame("F004", "001122334455667788990011", 9999999999).
frame("F005", "FFEEDDCCBBAA998877665544", 2259087609).
frame("F006", "0102030405060708090A0B0C", 1234567890).

.decl frame_crc(frame_id: symbol, payload: symbol, stored_crc32: int64, computed_crc32: int64)
frame_crc(Id, Payload, Stored, crc32_ethernet(Payload)) :-
    frame(Id, Payload, Stored).

.decl valid_frame(frame_id: symbol, payload: symbol, stored_crc32: int64)
valid_frame(Id, Payload, Stored) :-
    frame_crc(Id, Payload, Stored, Stored).

.decl corrupt_frame(frame_id: symbol, stored_crc32: int64, computed_crc32: int64)
corrupt_frame(Id, Stored, Computed) :-
    frame_crc(Id, _, Stored, Computed),
    Computed != Stored.
"""


RELATIONS = ("frame_crc", "valid_frame", "corrupt_frame")


def run() -> dict[str, list[tuple]]:
    """Return all computed checksums plus valid/corrupt partitions."""
    with BatchProgram.from_string(SRC) as bp:
        bp.optimize()
        res = bp.evaluate()
        try:
            return {name: res.relation(name) for name in RELATIONS}
        finally:
            res.close()


if __name__ == "__main__":  # pragma: no cover
    for rel, rows in run().items():
        print(f"== {rel} ==")
        for row in rows:
            print(row)
