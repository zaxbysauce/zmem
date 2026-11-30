"""#514 sidecar safety seams not coupled to the public CLI acceptance test."""
from __future__ import annotations

import json
import runpy
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import _store_guard  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "memory" / "scripts"))

from storelib.delivery_ledger import _hashed_name, _session_key  # noqa: E402
from storelib import obligations  # noqa: E402

NS = "project:obligation-supplemental"


class ObligationSupplementalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="zmem-514-supp-")
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE memory (
                id TEXT PRIMARY KEY, namespace TEXT NOT NULL, content TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '', source_ref TEXT NOT NULL DEFAULT '',
                valid_from TEXT NOT NULL DEFAULT '', valid_until TEXT NOT NULL DEFAULT '',
                superseded_at TEXT, type TEXT NOT NULL DEFAULT 'fact',
                source_hash TEXT NOT NULL DEFAULT '', confidence REAL NOT NULL DEFAULT 0.9,
                signal TEXT NOT NULL DEFAULT 'test', update_of TEXT NOT NULL DEFAULT '',
                taint TEXT NOT NULL DEFAULT 'trusted_internal', trust_score REAL NOT NULL DEFAULT 1.0,
                applied_count INTEGER NOT NULL DEFAULT 0, violated_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE memory_expiry (memory_id TEXT PRIMARY KEY, inject_until TEXT NOT NULL);
        """)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _memory(self, memory_id: str, content: str, namespace: str = NS):
        self.conn.execute("INSERT INTO memory(id,namespace,content) VALUES (?,?,?)",
                          (memory_id, namespace, content))
        self.conn.commit()

    def _legacy_entries(self, sid: str, entries: list[dict]):
        name = _hashed_name(_session_key(sid), ".obligations")
        path = Path(self.tmp) / "ops" / str(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries), encoding="utf-8")

    def test_secret_shaped_operation_is_refused_without_sidecar(self):
        self._memory("safe-1", "ordinary recovery guidance")
        with self.assertRaises(ValueError):
            obligations.put(self.conn, self.tmp, NS, "secret-op", "safe-1",
                            "git stash pop AKIAIOSFODNN7EXAMPLE", "2099-01-01T00:00:00Z")
        self.assertFalse((Path(self.tmp) / "ops").exists())

    def test_same_second_valid_from_and_inject_expiry_use_utc_instants(self):
        self._memory("current-row", "ordinary recovery guidance")
        self.conn.execute(
            "UPDATE memory SET valid_from=? WHERE id=?",
            ("2026-01-01T12:00:00Z", "current-row"),
        )
        self.conn.execute(
            "INSERT INTO memory_expiry VALUES (?,?)",
            ("current-row", "2026-01-01T12:00:01Z"),
        )
        now = datetime(2026, 1, 1, 12, 0, 0, 500000, tzinfo=timezone.utc)
        with patch.object(obligations, "_utc_now", return_value=now):
            self.assertIsNotNone(obligations.eligible_memory(self.conn, NS, "current-row"))
        expiry = datetime(2026, 1, 1, 12, 0, 1, tzinfo=timezone.utc)
        with patch.object(obligations, "_utc_now", return_value=expiry):
            self.assertIsNone(obligations.eligible_memory(self.conn, NS, "current-row"))

    def test_standalone_gate_admits_only_known_single_command_tools(self):
        body = runpy.run_path(str(ROOT / "hooks" / "lib" / "zmem-recall-body.py"))
        gate = body["_pretool_cheap_read"]
        self.assertEqual(gate({"tool_name": "Bash", "tool_input": {"command": "git status"}}),
                         "git status")
        self.assertEqual(gate({"tool_name": "Write", "tool_input": {"command": "git status"}}), "")
        self.assertEqual(gate({"tool_name": "Bash", "tool_input": {"command": "cat file\npwd"}}), "")
        self.assertEqual(obligations.normalize_operation("git stash pop\npwd"), "")

    def test_preview_backstop_rejects_expired_and_legacy_secret_rows(self):
        self._memory("safe-2", "ordinary recovery guidance")
        self._memory("secret-2", "password=correct-horse-battery-staple")
        sid = "legacy-preview"
        self._legacy_entries(sid, [
            {"memory_id": "safe-2", "namespace": NS, "operation": "git stash pop",
             "expires_at": "2000-01-01T00:00:00Z"},
            {"memory_id": "secret-2", "namespace": NS, "operation": "git stash pop",
             "expires_at": "2099-01-01T00:00:00Z"},
        ])
        # This is the renderer backstop seam: an old sidecar bypassing `put`
        # still supplies no preview candidate for the renderer to disclose.
        self.assertEqual(obligations.preview_entries(self.conn, self.tmp, NS, sid), [])


if __name__ == "__main__":
    unittest.main()
