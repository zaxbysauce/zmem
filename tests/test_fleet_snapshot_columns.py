"""Offline snapshot projection and mixed-version row compatibility."""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import _store_guard  # noqa: F401 (issue #244 isolation guard)

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from fleet import snapshot  # noqa: E402

_MEMORY_ID = "948f3ac1-22c4-407a-9f54-3ecc1829b987"
_LEGACY_ROW = [
    _MEMORY_ID, "user:global", "note", "offline revision test", "", "fixture",
    0.5, "explicit", "2026-11-03T00:00:00Z", "", "", "trusted_internal",
    "2026-11-03T00:00:00Z", None, None, None, 0.5, 0, 0, None, None,
    0, None, 0, None,
]


class SnapshotRevisionTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="zmem-snapshot-revision-")
        self.addCleanup(scratch.cleanup)
        self.env = {"ZMEM_DATA": scratch.name}

    def build(self, row):
        return snapshot._build_from_payload(
            {"rows": [row], "payload_bytes": 512, "snapshot_revision": 7},
            self.env,
        )

    def read_revision(self, snapshot_path):
        with closing(sqlite3.connect(snapshot_path)) as conn:
            return conn.execute(
                "SELECT state_rev FROM memory WHERE id=?", (_MEMORY_ID,),
            ).fetchone()

    def test_projection_and_materialized_revision(self):
        self.assertEqual(snapshot._SNAPSHOT_COLUMNS.split(", ")[-1], "state_rev")
        self.assertEqual(self.read_revision(self.build([*_LEGACY_ROW, 12])), (12,))

    def test_legacy_payload_defaults_to_zero(self):
        self.assertEqual(self.read_revision(self.build(_LEGACY_ROW)), (0,))

    def test_invalid_revision_does_not_replace_previous_snapshot(self):
        path = self.build(_LEGACY_ROW)
        previous = path.read_bytes()
        for revision in (-1, 1 << 63, True, "12", 1.5, None):
            with self.subTest(revision=revision), self.assertRaisesRegex(ValueError, "state_rev"):
                self.build([*_LEGACY_ROW, revision])
        self.assertEqual(path.read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()
