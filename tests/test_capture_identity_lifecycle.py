"""Capture identity remains effective during destructive maintenance."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock


TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
SCRIPTS = ROOT / "skills" / "memory" / "scripts"
STORE = SCRIPTS / "store.py"
sys.path.insert(0, str(TESTS))
import _store_guard  # noqa: E402,F401

sys.path.insert(0, str(SCRIPTS))
consolidate = importlib.import_module("storelib.consolidate")


NAMESPACE = "project:capture-identity-lifecycle"


def _store_module(store_path: Path, models_path: Path):
    spec = importlib.util.spec_from_file_location(
        f"capture_identity_lifecycle_{id(store_path)}", STORE,
    )
    with mock.patch.dict(os.environ, {
        "ZMEM_STORE": str(store_path),
        "ZMEM_MODELS_DIR": str(models_path),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
    }, clear=False):
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
    return module


def _raw_add(module, conn, content: str, tags: str) -> str:
    memory_id = str(uuid.uuid4())
    timestamp = module.now_iso()
    conn.execute(
        """INSERT INTO memory
           (id, namespace, type, content, tags, source_ref, source_hash,
            confidence, signal, valid_from, superseded_at, ingestion_ts,
            retrieval_count, last_retrieved)
           VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?,NULL)""",
        (memory_id, NAMESPACE, "fact", content, tags, "", "", 0.8, "test",
         timestamp, timestamp, 0),
    )
    conn.commit()
    return memory_id


class CaptureLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-capture-lifecycle-"))
        models = self.tmp / "no-models"
        models.mkdir()
        self.store = _store_module(self.tmp / "store.sqlite", models)
        self.conn = self.store.connect()
        self.store.init_db(self.conn)
        self.store.migrate(self.conn)

    def tearDown(self) -> None:
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _assert_both_remain_live(self, left: str, right: str) -> None:
        report = consolidate.consolidate(self.conn, force=True)
        rows = self.conn.execute(
            "SELECT id FROM memory WHERE id IN (?, ?) AND superseded_at IS NULL",
            (left, right),
        ).fetchall()
        self.assertEqual({row["id"] for row in rows}, {left, right})
        self.assertEqual(report["merged"], 0)

    def test_distinct_automatic_station_identities_survive_consolidation(self) -> None:
        first = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1101",
        )
        second = _raw_add(
            self.store, self.conn,
            "Station 1102 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1102",
        )
        self._assert_both_remain_live(first, second)

    def test_conflicting_same_station_measurements_survive_consolidation(self) -> None:
        first = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1101",
        )
        second = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8354 mV.",
            "zmem:captured:captured-station-1101",
        )
        self._assert_both_remain_live(first, second)

    def test_equal_capture_is_a_positive_control_for_the_same_merge_path(self) -> None:
        first = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1101",
        )
        second = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts for rack B.",
            "zmem:captured:captured-station-1101",
        )
        report = consolidate.consolidate(self.conn, force=True)
        rows = self.conn.execute(
            "SELECT id FROM memory WHERE id IN (?, ?) AND superseded_at IS NULL",
            (first, second),
        ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(report["merged"], 1)

    def test_context_keeper_cannot_tunnel_between_conflicting_captures(self) -> None:
        contextual = _raw_add(
            self.store, self.conn,
            "The calibration reading is 8341 millivolts.",
            "calibration",
        )
        first = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1101",
        )
        second = _raw_add(
            self.store, self.conn,
            "Station 1102 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1102",
        )
        report = consolidate.consolidate(self.conn, force=True)
        rows = self.conn.execute(
            "SELECT id FROM memory WHERE id IN (?, ?, ?) AND superseded_at IS NULL",
            (contextual, first, second),
        ).fetchall()
        self.assertEqual({row["id"] for row in rows}, {contextual, first, second})
        self.assertEqual(report["merged"], 0)

    def test_second_pass_and_later_conflicting_capture_remain_separate(self) -> None:
        first = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts.",
            "zmem:captured:captured-station-1101",
        )
        duplicate = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8341 millivolts for rack B.",
            "zmem:captured:captured-station-1101",
        )
        first_report = consolidate.consolidate(self.conn, force=True)
        self.assertEqual(first_report["merged"], 1)
        survivor = self.conn.execute(
            "SELECT id FROM memory WHERE id IN (?, ?) AND superseded_at IS NULL",
            (first, duplicate),
        ).fetchone()["id"]
        second_report = consolidate.consolidate(self.conn, force=True)
        self.assertEqual(second_report["merged"], 0)
        conflict = _raw_add(
            self.store, self.conn,
            "Station 1101 calibration reading is 8354 mV.",
            "zmem:captured:captured-station-1101",
        )
        third_report = consolidate.consolidate(self.conn, force=True)
        live = self.conn.execute(
            "SELECT id FROM memory WHERE id IN (?, ?) AND superseded_at IS NULL",
            (survivor, conflict),
        ).fetchall()
        self.assertEqual({row["id"] for row in live}, {survivor, conflict})
        self.assertEqual(third_report["merged"], 0)

    def test_legacy_rows_gain_identity_only_for_the_decision(self) -> None:
        seed = {
            "id": "legacy-station-1101",
            "content": "Station 1101 calibration reading is 8341 millivolts.",
            "tags": "calibration",
            "type": "fact",
            "rowid": 1,
        }
        neighbor = {
            "id": "legacy-station-1102",
            "content": "Station 1102 calibration reading is 8341 millivolts.",
            "tags": "calibration",
            "type": "fact",
            "rowid": 2,
        }
        self.assertEqual(consolidate._admitted_neighbors(seed, [(neighbor, 0.99)]), [])
        self.assertEqual(seed["tags"], "calibration")
        self.assertEqual(neighbor["tags"], "calibration")

    def test_explicit_same_subject_admission_remains_unchanged(self) -> None:
        seed = {
            "id": "explicit-keeper",
            "content": "Task status is pending review.",
            "tags": "task:operator-9",
            "type": "fact",
            "rowid": 1,
        }
        neighbor = {
            "id": "explicit-neighbor",
            "content": "Task status remains pending review today.",
            "tags": "task:operator-9",
            "type": "fact",
            "rowid": 2,
        }
        self.assertEqual(
            consolidate._admitted_neighbors(seed, [(neighbor, 0.99)]),
            [(neighbor, 0.99)],
        )


if __name__ == "__main__":
    unittest.main()
