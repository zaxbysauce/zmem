"""#514 sidecar safety seams not coupled to the public CLI acceptance test."""
from __future__ import annotations

import json
import os
import runpy
import shutil
import sqlite3
import subprocess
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
from storelib.delivery_ledger import commit_reservation, delivered, record_undelivered, reserve  # noqa: E402
from storelib import delivery_ledger, obligations  # noqa: E402

NS = "project:obligation-supplemental"
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
SESSION_START = ROOT / "hooks" / "lib" / "zmem-session-start-payload.py"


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
        return path

    def test_valid_peers_survive_a_bad_row_and_corrupt_file_is_preserved(self):
        self._memory("one", "ordinary one")
        other_namespace = "project:obligation-other"
        self._memory("two", "ordinary two", other_namespace)
        expiry = "2099-01-01T00:00:00Z"
        operation = "git stash pop"
        peer = dict(memory_id="two", namespace=other_namespace,
                    operation=operation, expires_at=expiry)
        path = self._legacy_entries("mixed", [{"generation": []}, peer])
        obligations.put(self.conn, self.tmp, NS, "mixed", "one", operation, expiry)
        self.assertEqual(obligations.pending(self.conn, self.tmp, other_namespace, "mixed"), [peer])
        overflowing = [peer] * 65
        for corrupt in (json.dumps(overflowing), "[" * 2000 + "]" * 2000):
            path.write_text(corrupt, encoding="utf-8")
            self.assertEqual(obligations.pending(self.conn, self.tmp, other_namespace, "mixed"), [])
            with self.assertRaises(OSError):
                obligations.remove(self.tmp, other_namespace, "mixed", "two")
            with self.assertRaises(OSError):
                obligations.put(self.conn, self.tmp, NS, "mixed", "one", operation, expiry)
            self.assertEqual(path.read_text(encoding="utf-8"), corrupt)

    def test_capacity_and_scope_refusals_preserve_existing_state(self):
        self._memory("target", "memory text must stay in SQLite")
        expiry = "2099-01-01T00:00:00Z"
        operation = "git stash pop"
        peer = dict(namespace="project:obligation-other", operation=operation, expires_at=expiry)
        path = self._legacy_entries("full", [dict(peer, memory_id=f"peer-{i}") for i in range(64)])
        before = path.read_bytes()
        with self.assertRaises(obligations.ObligationCapacityError):
            obligations.put(self.conn, self.tmp, NS, "full", "target", operation, expiry)
        self.assertFalse(obligations.remove(self.tmp, NS, "full", "peer-1"))
        self.assertFalse(obligations.remove(self.tmp, peer["namespace"], "other-session", "peer-1"))
        for namespace, session, memory in (("bad scope", "full", "target"), (NS, " ", "target"),
                                          (NS, "full", "bad memory")):
            with self.assertRaises(ValueError):
                obligations.remove(self.tmp, namespace, session, memory)
        with self.assertRaises(ValueError):
            obligations.put(self.conn, self.tmp, NS, "full", "target", operation,
                            "0001-01-01T00:00:00+01:00")
        self.assertEqual(path.read_bytes(), before)
        obligations.put(self.conn, self.tmp, NS, "normal", "target", operation, expiry)
        normal_path = Path(self.tmp) / "ops" / _hashed_name("normal", ".obligations")
        self.assertNotIn(b"memory text must stay in SQLite", normal_path.read_bytes())
        self.assertTrue(obligations.remove(self.tmp, NS, "normal", "target"))
        self.assertFalse(obligations.remove(self.tmp, NS, "normal", "target"))

    def test_secret_shaped_operation_is_refused_without_sidecar(self):
        self._memory("safe-1", "ordinary recovery guidance")
        for operation in ("git stash pop AKIAIOSFODNN7EXAMPLE", "curl --user fixture:example",
                          "curl -ufixture:example", "mysql -uroot -pfixtureexample",
                          "aws --secret-access-key=fixtureexample"):
            with self.subTest(operation=operation), self.assertRaises(ValueError):
                obligations.put(self.conn, self.tmp, NS, "secret-op", "safe-1", operation,
                                "2099-01-01T00:00:00Z")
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

    def test_expired_entries_are_pruned_before_the_cap_is_applied(self):
        self._memory("safe-cap", "ordinary recovery guidance")
        sid = "expired-cap"
        self._legacy_entries(sid, [
            {"memory_id": "old-%d" % index, "namespace": NS,
             "operation": "git stash pop", "expires_at": "2000-01-01T00:00:00Z"}
            for index in range(64)
        ])
        obligations.put(self.conn, self.tmp, NS, sid, "safe-cap", "git stash pop",
                        "2099-01-01T00:00:00Z")
        self.assertEqual([row["memory_id"] for row in obligations.pending(
            self.conn, self.tmp, NS, sid)], ["safe-cap"])

    def _marked_row(self, sid):
        marker, = obligations.pending(self.conn, self.tmp, NS, sid, include_generation=True)
        return {"id": marker["memory_id"], "content": "x", "_obligation_namespace": NS,
                "_obligation_operation": marker["operation"],
                "_obligation_generation": marker.get("generation")}

    def test_due_marker_allows_one_ack_after_ordinary_delivery(self):
        self._memory("safe-ack", "ordinary recovery guidance")
        sid = "ordinary-first"
        obligations.put(self.conn, self.tmp, NS, sid, "safe-ack", "git stash pop",
                        "2099-01-01T00:00:00Z")
        self.assertEqual(record_undelivered(self.tmp, sid, [{"id": "safe-ack", "content": "x"}],
                                            "pretool"), ["safe-ack"])
        marked = self._marked_row(sid)
        stale = reserve(self.tmp, sid, [marked], "pretool")
        self.assertIsInstance(stale, str)
        obligations.put(self.conn, self.tmp, NS, sid, "safe-ack", "git stash apply",
                        "2099-01-01T00:00:00Z")
        self.assertEqual(commit_reservation(self.tmp, stale)["committed"], [])
        self.assertEqual([row["operation"] for row in obligations.pending(
            self.conn, self.tmp, NS, sid)], ["git stash apply"])

        obligations.put(self.conn, self.tmp, NS, sid, "safe-ack", "git stash pop",
                        "2099-01-01T00:00:00Z")
        marked = self._marked_row(sid)
        reservation = reserve(self.tmp, sid, [marked], "pretool")
        self.assertIsInstance(reservation, str)
        second = reserve(self.tmp, sid, [marked], "pretool")
        self.assertIsInstance(second, str)
        with patch.object(delivery_ledger, "_publish_segment", return_value=None):
            self.assertEqual(commit_reservation(self.tmp, reservation)["committed"], [])
        self.assertEqual([row["memory_id"] for row in obligations.pending(
            self.conn, self.tmp, NS, sid)], ["safe-ack"])
        result = commit_reservation(self.tmp, second)
        self.assertEqual(result["committed"], ["safe-ack"])
        self.assertFalse(result["duplicate"], result)
        self.assertEqual(obligations.pending(self.conn, self.tmp, NS, sid), [])
        self.assertTrue(commit_reservation(self.tmp, second)["duplicate"])

    def test_same_operation_ack_requires_the_current_registration(self):
        mid, sid = "safe-reput", "replaced-marker"
        self._memory(mid, "ordinary recovery guidance")
        expires = "2099-01-01T00:00:00Z"
        legacy = {"memory_id": mid, "namespace": NS, "operation": "git stash pop",
                  "expires_at": expires}
        self._legacy_entries(sid, [legacy])
        legacy_reservation = reserve(self.tmp, sid, [self._marked_row(sid)], "pretool")
        self.assertIsInstance(legacy_reservation, str)
        obligations.remove(self.tmp, NS, sid, mid)

        public_row = obligations.put(self.conn, self.tmp, NS, sid, mid, "git stash pop", expires)
        self.assertEqual(public_row, legacy)
        original_row = self._marked_row(sid)
        original = reserve(self.tmp, sid, [original_row], "pretool")
        self.assertIsInstance(original, str)
        obligations.remove(self.tmp, NS, sid, mid)
        obligations.put(self.conn, self.tmp, NS, sid, mid, "git stash pop", expires)

        current = self._marked_row(sid)
        self.assertNotEqual(current["_obligation_generation"], original_row["_obligation_generation"])
        for stale in (legacy_reservation, original):
            self.assertEqual(commit_reservation(self.tmp, stale)["committed"], [])
        self.assertEqual(obligations.pending(self.conn, self.tmp, NS, sid), [legacy])
        reservation = reserve(self.tmp, sid, [current], "pretool")
        self.assertIsInstance(reservation, str)
        obligations.put(self.conn, self.tmp, NS, sid, mid, "git stash pop", "2098-01-01T00:00:00Z")
        obligations.put(self.conn, self.tmp, NS, sid, mid, "git stash apply", "2000-01-01T00:00:00Z")
        self.assertEqual(obligations.pending(self.conn, self.tmp, NS, sid),
                         [{**legacy, "expires_at": "2098-01-01T00:00:00Z"}])
        self.assertEqual(commit_reservation(self.tmp, reservation)["committed"], [mid])
        self.assertEqual(obligations.pending(self.conn, self.tmp, NS, sid), [])


class ObligationSessionStartTest(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="zmem-obligation-start-")
        self.addCleanup(scratch.cleanup)
        self.data = Path(scratch.name)
        self.sid = "preview-session"
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("ZMEM_")}
        self.env.update(ZMEM_DATA=str(self.data), ZMEM_STORE=str(self.data / "store.sqlite"),
                        ZMEM_MODELS_DIR=str(self.data / "no-models"),
                        ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_REKEY="0",
                        ZMEM_EMBED_PROFILE="fake", ZMEM_INJECT="1", PYTHONUTF8="1")

    def _run(self, script, *args):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", str(script), *args], env=self.env, cwd=ROOT,
            capture_output=True, text=True, timeout=25,
        )

    def _cli(self, *args):
        result = self._run(STORE, *args, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _add(self):
        return self._cli("add", "--namespace", NS, "--type", "fact",
                         "--content", "stash recovery full instruction rare-tail-abalone",
                         "--signal", "test", "--confidence", "0.9")["id"]

    def _put_args(self, memory_id, operation):
        return ("obligation", "put", "--namespace", NS, "--session-id", self.sid,
                "--memory-id", memory_id, "--operation", operation,
                "--expires-at", "2099-01-01T00:00:00Z")

    def _preview(self):
        absent = str(self.data / "absent")
        result = self._run(
            SESSION_START, absent, absent, str(STORE), str(self.data), str(self.data),
            str(self.data), NS, "2000", "zcode", str(self.data), absent, self.sid,
            "{}", "startup", "zcode",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        payloads = [
            json.loads(line.removeprefix("<<<ZMEM_JSON>>>").removesuffix("<<<END>>>"))
            for line in result.stdout.splitlines()
            if line.startswith("<<<ZMEM_JSON>>>") and line.endswith("<<<END>>>")
        ]
        self.assertTrue(payloads, result.stdout)
        return "\n".join(
            event.get("additionalContext", "") or event.get("hookSpecificOutput", {}).get("additionalContext", "")
            for event in payloads
        )

    def test_cli_remove_reports_scope_noop_and_lock_refusal(self):
        memory_id = self._add()
        self._cli(*self._put_args(memory_id, "git stash pop"))
        remove = ("obligation", "cancel", "--namespace", NS, "--memory-id", memory_id)
        self.assertFalse(self._cli(*remove, "--session-id", "foreign-session")["removed"])
        invalid = self._run(STORE, *remove, "--session-id", " ", "--json")
        self.assertEqual(invalid.returncode, 2, invalid.stderr)
        with delivery_ledger._delivery_state_lock(str(self.data)):
            locked = self._run(STORE, *remove, "--session-id", self.sid, "--json")
        self.assertEqual(locked.returncode, 1, locked.stderr)
        self.assertIn("local state is unavailable", locked.stderr)
        self.assertNotIn("Traceback", locked.stderr)
        self.assertTrue(self._cli(*remove, "--session-id", self.sid)["removed"])

    def test_due_obligation_delivers_unrelated_memory_once(self):
        marker = "rare-tail-abalone"
        memory_id = self._add()
        operation = "git rebase upstream"
        event = ("prefetch", "--namespace", NS, "--session-id", self.sid,
                 "--query", operation, "--moment", "pretool", "--for-injection", "--lane", "zcode")
        self.assertNotIn(marker, self._cli(*event)["rendered"])
        self._cli(*self._put_args(memory_id, operation))
        self.assertIn(marker, self._cli(*event)["rendered"])
        self.assertNotIn(marker, self._cli(*event)["rendered"])

    def test_session_start_preview_leaves_pending_and_body_available_by_id(self):
        memory_id = self._add()
        self._cli(*self._put_args(memory_id, "git stash pop"))
        selector = self._cli(
            "recent", "--namespace", NS, "--limit", "3", "--include-global",
            "--global-limit", "2", "--no-bump", "--for-injection", "--session-id",
            self.sid, "--moment", "session_start", "--lane", "zcode",
        )
        self.assertIn("READY obligation", selector["rendered"], selector)
        context = self._preview()
        self.assertIn("READY obligation", context)
        self.assertIn(f"[{memory_id}]", context)
        self.assertIn("git stash pop", context)
        self.assertNotIn("rare-tail-abalone", context)
        pending = self._cli("obligation", "list", "--namespace", NS, "--session-id", self.sid)
        self.assertEqual([entry["memory_id"] for entry in pending["pending"]], [memory_id])
        self.assertNotIn(memory_id, {entry["id"] for entry in delivered(str(self.data), self.sid)})
        lookup = self._run(STORE, "get", "--id", memory_id)
        self.assertEqual(lookup.returncode, 0, lookup.stderr)
        self.assertIn("rare-tail-abalone", lookup.stdout)

    def test_refused_cli_operation_leaves_existing_sidecar_and_preview_unchanged(self):
        memory_id = self._add()
        self._cli(*self._put_args(memory_id, "git stash pop"))
        filename = _hashed_name(_session_key(self.sid), ".obligations")
        sidecar = self.data / "ops" / filename
        before = sidecar.read_bytes()
        secret_shaped = "AKIAIOSFODNN7EXAMPLE"
        result = self._run(STORE, *self._put_args(memory_id, f"git stash pop {secret_shaped}"), "--json")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(secret_shaped, result.stdout + result.stderr)
        self.assertEqual(sidecar.read_bytes(), before)
        context = self._preview()
        self.assertIn("READY obligation", context)
        self.assertNotIn(secret_shaped, context)

    def test_due_obligation_respects_passive_trust_taint_and_risk(self):
        memory_id = self._add()
        self._cli(*self._put_args(memory_id, "git stash pop"))
        for taint, trust, tags in (
            ("trusted_internal", 0.0, ""),
            ("untrusted_web", 1.0, ""),
            ("trusted_internal", 1.0, "prompt-injection-risk"),
        ):
            conn = sqlite3.connect(self.data / "store.sqlite")
            try:
                conn.execute("UPDATE memory SET taint=?, trust_score=?, tags=? WHERE id=?",
                             (taint, trust, tags, memory_id))
                conn.commit()
            finally:
                conn.close()
            result = self._cli("prefetch", "--namespace", NS, "--session-id", self.sid,
                               "--query", "git stash pop", "--moment", "pretool",
                               "--for-injection", "--lane", "zcode")
            self.assertNotIn("rare-tail-abalone", result["rendered"])
            self.assertNotIn(memory_id, {entry["id"] for entry in delivered(str(self.data), self.sid)})
        pending = self._cli("obligation", "list", "--namespace", NS, "--session-id", self.sid)
        self.assertEqual([entry["memory_id"] for entry in pending["pending"]], [memory_id])


if __name__ == "__main__":
    unittest.main()
