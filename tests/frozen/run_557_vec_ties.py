"""Measure sqlite-vec tie selection for candidates beyond the KNN cap."""
from __future__ import annotations

import json
import sqlite3
import struct
import sys
from contextlib import closing


PROFILE = "sqlite-vec vec0 tie probe; 2D float32 LE; vector=(1.0, 0.0); K=4; candidates=12"
IDS = tuple("candidate-%02d" % i for i in range(1, 13))
QUERY = struct.pack("<2f", 1.0, 0.0)


def run_order(sqlite_vec, arrival_order):
    with closing(sqlite3.connect(":memory:")) as connection:
        connection.enable_load_extension(True)
        sqlite_vec.load(connection)
        connection.enable_load_extension(False)
        connection.execute(
            "CREATE VIRTUAL TABLE candidates USING vec0(embedding float[2], id TEXT)"
        )
        connection.executemany(
            "INSERT INTO candidates(id, embedding) VALUES (?, ?)",
            ((identifier, QUERY) for identifier in arrival_order),
        )
        rows = connection.execute(
            "SELECT id, distance FROM candidates WHERE embedding MATCH ? AND k = 4",
            (QUERY,),
        ).fetchall()
    return [(identifier, float(distance)) for identifier, distance in rows]


def main():
    try:
        import sqlite_vec
    except (ImportError, OSError) as exc:
        print("SKIP sqlite_vec unavailable: %r" % (exc,))
        print("Run with the project Python environment that has sqlite-vec installed; "
              "the module must load vec0 into Python sqlite3.")
        return 0

    forward = run_order(sqlite_vec, IDS)
    reverse = run_order(sqlite_vec, tuple(reversed(IDS)))
    for rows in (forward, reverse):
        assert len(rows) == len({identifier for identifier, _ in rows}) == 4, rows
        assert all(identifier in IDS and distance == 0.0 for identifier, distance in rows), rows
    print(json.dumps({
        "profile": PROFILE,
        "fixture": "struct.pack('<2f', 1.0, 0.0)",
        "forward": forward,
        "reverse": reverse,
        "same_selected_ids_and_order": [item[0] for item in forward] == [item[0] for item in reverse],
        "same_scores": [item[1] for item in forward] == [item[1] for item in reverse],
        "diagnostic": "The tie-break must participate in choosing the K candidates. Sorting afterward only orders the retained candidates.",
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
