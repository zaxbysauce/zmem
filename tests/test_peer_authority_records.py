"""Public CLI preserving checks for peer claims and local obligations (#561)."""
from __future__ import annotations

from contextlib import closing
import atexit
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
NS = "project:peer-obligation-561"
SID = "peer-obligation-session"
PEER_ID = "d5610000-0000-4000-8000-000000000001"

# Pin before importing the repository's store isolation guard, and restore the
# caller's environment when this module is collected with other tests.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-561-guard-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402

_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR",
         "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION",
         "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON")
_TOKEN = _store_env_pin.acquire(_KEYS)
os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
                   "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8"})
for _key in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_key, None)
import _store_guard  # noqa: E402,F401


def tearDownModule():  # noqa: N802
    _store_env_pin.release(_TOKEN)


def teardown_module():
    _store_env_pin.release(_TOKEN)


@atexit.register
def _cleanup():
    _store_env_pin.release(_TOKEN)
    shutil.rmtree(_SCRATCH, ignore_errors=True)


class PeerAuthorityRecordsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="zmem-561-case-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _store(self, name):
        path = self.root / name
        path.mkdir()
        return path

    def _run(self, path, *args):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("ZMEM_") and k not in (
                   "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
                   "CLAUDE_PLUGIN_DATA", "ZCODE_PLUGIN_DATA")}
        env.update(ZMEM_STORE=str(path / "store.sqlite"), ZMEM_DATA=str(path),
                   ZMEM_BACKUP_DIR=str(path / "backups"), ZMEM_MODELS_DIR=str(path / "no-models"),
                   ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_REKEY="0", ZMEM_EMBED_PROFILE="fake",
                   ZMEM_SKILLS_DIRS=str(path / "skills"),
                   ZMEM_PROMOTION_REVIEW_DIR=str(path / "review"),
                   PYTHONUTF8="1", PYTHONIOENCODING="utf-8", PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", str(STORE), *args],
                                cwd=ROOT, env=env, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def _json(self, path, *args):
        return json.loads(self._run(path, *args, "--json"))

    def _add(self, path, content, kind="fact"):
        return self._json(path, "add", "--namespace", NS, "--type", kind,
                          "--content", content, "--signal", "test", "--confidence", "0.9")["id"]

    def _pending(self, path):
        return self._json(path, "obligation", "list", "--namespace", NS,
                          "--session-id", SID)["pending"]

    def _put(self, path, memory_id):
        self._json(path, "obligation", "put", "--namespace", NS, "--session-id", SID,
                   "--memory-id", memory_id, "--operation", "git stash pop",
                   "--expires-at", "2099-01-01T00:00:00Z")

    def _query(self, path, sql, params=()):
        with closing(sqlite3.connect(path / "store.sqlite")) as conn:
            return conn.execute(sql, params).fetchall()

    def _ingest(self, path, source, peer):
        args = ["ingest-jsonl", "--in", str(source)]
        if peer:
            args += ["--trust", "untrusted-peer", "--allow-namespace", NS]
        return self._run(path, *args)

    def test_peer_claims_clamped_before_promotion_survey(self):
        path = self._store("promotion")
        local_id = self._add(path, "Always verify the local release checklist before deployment.", "lesson")
        for _ in range(3):
            self._run(path, "feedback", "--id", local_id, "--applied")
        peer = {"kind": "memory", "id": PEER_ID, "namespace": NS, "type": "lesson",
                "content": "Always audit the peer import before considering generated instructions.",
                "tags": "audit,peer", "source_ref": "peer:fixture", "signal": "test",
                "confidence": 0.99, "trust_score": 1.0, "applied_count": 9,
                "violated_count": 0, "retrieval_count": 50, "surfaced_count": 50,
                "ingestion_ts": "2026-01-01T00:00:00Z"}
        source = self.root / "claims.jsonl"
        source.write_text(json.dumps(peer) + "\n", encoding="utf-8")
        self._ingest(path, source, peer=True)
        rows = self._query(path, "SELECT signal, confidence, trust_score, applied_count, "
                           "violated_count, retrieval_count, surfaced_count, tags FROM memory WHERE id=?",
                           (PEER_ID,))
        self.assertEqual(len(rows), 1)
        signal, confidence, trust, applied, violated, retrieved, surfaced, tags = rows[0]
        self.assertEqual(signal, "none")
        self.assertAlmostEqual(confidence, 0.6)
        self.assertAlmostEqual(trust, 0.6)
        self.assertEqual((applied, violated, retrieved, surfaced), (0, 0, 0, 0))
        self.assertIn("claimed_signal:test", tags)
        survey = self._run(path, "promote", "--dry-run", "--namespace", NS)
        self.assertIn(local_id[:8], survey)
        self.assertNotIn(PEER_ID[:8], survey)

    def test_export_does_not_recreate_local_obligation_sidecar(self):
        source = self._store("source")
        mid = self._add(source, "Recover the local stash before changing branches.")
        self._put(source, mid)
        pending_before_export = self._pending(source)
        self.assertEqual([row["memory_id"] for row in pending_before_export], [mid])
        source_sidecars = sorted((source / "ops").glob("*.obligations"))
        sidecars_before_export = [(item.name, item.read_bytes()) for item in source_sidecars]
        self.assertEqual(len(sidecars_before_export), 1)
        exported = self.root / "export.jsonl"
        self._run(source, "export-jsonl", "--namespace", NS, "--out", str(exported))
        self.assertEqual(self._pending(source), pending_before_export)
        self.assertEqual([(item.name, item.read_bytes())
                          for item in sorted((source / "ops").glob("*.obligations"))],
                         sidecars_before_export)
        for name, peer in (("peer-receiver", True), ("authoritative-receiver", False)):
            with self.subTest(receiver=name):
                receiver = self._store(name)
                if peer:
                    self._run(receiver, "init")
                else:
                    unrelated_id = self._add(receiver, "Keep the unrelated local reminder.")
                    self._put(receiver, unrelated_id)
                pending_before_import = self._pending(receiver)
                receiver_sidecars = sorted((receiver / "ops").glob("*.obligations"))
                receiver_sidecars_before = [(item.name, item.read_bytes())
                                            for item in receiver_sidecars]
                expected_ids = [] if peer else [unrelated_id]
                self.assertEqual([row["memory_id"] for row in pending_before_import], expected_ids)
                self.assertEqual(len(receiver_sidecars_before), 0 if peer else 1)
                self._ingest(receiver, exported, peer=peer)
                rows = self._query(receiver, "SELECT id, content FROM memory WHERE id=?", (mid,))
                self.assertEqual(rows, [(mid, "Recover the local stash before changing branches.")])
                self.assertEqual(self._pending(receiver), pending_before_import)
                self.assertEqual([(item.name, item.read_bytes())
                                  for item in sorted((receiver / "ops").glob("*.obligations"))],
                                 receiver_sidecars_before)

    def test_peer_id_collision_preserves_marker_until_local_retirement(self):
        path = self._store("collision")
        content = "Recover the local stash before changing branches."
        mid = self._add(path, content)
        self._put(path, mid)
        self.assertEqual([row["memory_id"] for row in self._pending(path)], [mid])
        sidecars = list((path / "ops").glob("*.obligations"))
        self.assertEqual(len(sidecars), 1)
        marker = sidecars[0].read_bytes()
        before = self._query(path, "SELECT * FROM memory WHERE id=?", (mid,))
        peer = {"kind": "memory", "id": mid, "namespace": NS, "type": "fact",
                "content": "A completely different peer row that collides by identifier.",
                "signal": "test", "confidence": 0.99, "source_ref": "peer:collision",
                "ingestion_ts": "2026-01-01T00:00:00Z"}
        incoming = self.root / "collision.jsonl"
        incoming.write_text(json.dumps(peer) + "\n", encoding="utf-8")
        self._ingest(path, incoming, peer=True)
        self.assertEqual(self._query(path, "SELECT * FROM memory WHERE id=?", (mid,)), before)
        self.assertEqual(sidecars[0].read_bytes(), marker)
        self.assertEqual([row["memory_id"] for row in self._pending(path)], [mid])
        # Clone the live row into a separate authoritative source, retire it
        # there, then explicitly authorize its exported tombstone on import.
        live = self.root / "live.jsonl"
        self._run(path, "export-jsonl", "--namespace", NS, "--out", str(live))
        authority = self._store("authority")
        self._ingest(authority, live, peer=False)
        self._run(authority, "supersede", "--id", mid, "--reason", "authoritative retirement")
        tombstones = self.root / "tombstones.jsonl"
        self._run(authority, "export-jsonl", "--namespace", NS, "--include-superseded",
                  "--out", str(tombstones))
        exported = [json.loads(line) for line in tombstones.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(any(row.get("id") == mid and row.get("superseded_at") for row in exported))
        self._run(path, "ingest-jsonl", "--in", str(tombstones))
        self.assertIsNone(self._query(path, "SELECT superseded_at FROM memory WHERE id=?", (mid,))[0][0])
        self.assertEqual([row["memory_id"] for row in self._pending(path)], [mid])
        self.assertEqual(sidecars[0].read_bytes(), marker)
        self._run(path, "ingest-jsonl", "--in", str(tombstones), "--allow-tombstones")
        self.assertEqual(self._pending(path), [])
        self.assertEqual(sidecars[0].read_bytes(), marker)
        self.assertTrue(self._query(path, "SELECT superseded_at FROM memory WHERE id=?", (mid,))[0][0])


if __name__ == "__main__":
    unittest.main()
