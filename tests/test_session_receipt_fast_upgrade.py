"""CLI regression coverage for provisional fast terminal receipts (#515)."""
from __future__ import annotations

import _store_guard  # noqa: F401

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / "skills" / "memory" / "scripts" / "store.py"
NAMESPACE = "project:receipt-fast-upgrade"


class FastReceiptUpgradeCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-receipt-fast-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        env = {name: value for name, value in os.environ.items() if not name.startswith("ZMEM_")}
        env["ZMEM_STORE"] = str(self.tmp / "store.sqlite")
        env["ZMEM_DATA"] = str(self.tmp / "data")
        env.update(ZMEM_EMBED_PROFILE="fake", ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_AUTO_REKEY="0",
                   ZMEM_MODELS_DIR=str(self.tmp / "no-models"), PYTHONUTF8="1")
        return subprocess.run([sys.executable, str(STORE), *args], cwd=str(ROOT),
                              env=env, text=True, capture_output=True, timeout=30)

    def _acknowledged_id(self, sid: str) -> str:
        token = uuid.uuid4().hex
        added = self._cli("add", "--namespace", NAMESPACE, "--type", "fact",
                          "--content", "fast receipt acknowledgement " + token,
                          "--signal", "test", "--confidence", "0.9", "--json")
        self.assertEqual(added.returncode, 0, added.stderr)
        memory_id = json.loads(added.stdout)["id"]
        reserved = self._cli(
            "prefetch", "--query", "fast receipt acknowledgement " + token,
            "--namespace", NAMESPACE, "--session-id", sid, "--moment", "user_prompt",
            "--lane", "codex", "--for-injection", "--json", "--reserve", "--global-limit", "0")
        self.assertEqual(reserved.returncode, 0, reserved.stderr)
        reservation = json.loads(reserved.stdout).get("reservation")
        self.assertTrue(reservation)
        ack = self._cli("prefetch-ack", "--reservation", str(reservation))
        self.assertEqual(ack.returncode, 0, ack.stderr)
        self.assertEqual(json.loads(ack.stdout).get("committed"), [memory_id])
        return memory_id

    def _clear(self, sid: str, transcript: Path, *extra: str, namespace: str = NAMESPACE) -> dict:
        result = self._cli("delivery-clear", "--session-id", sid,
                           "--namespace", namespace, "--transcript", str(transcript),
                           "--json", *extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)["receipt"]

    def test_fast_receipt_is_provisional_then_explicit_cli_capture_upgrades_once(self):
        sid = "fast-upgrade-" + uuid.uuid4().hex[:12]
        memory_id = self._acknowledged_id(sid)
        transcript = self.tmp / "small.jsonl"
        transcript.write_text(json.dumps({"type": "message", "sessionId": sid,
            "timestamp": 4102444800.0, "message": {"role": "assistant",
            "content": "used " + memory_id}}) + "\n", encoding="utf-8")
        fast = self._clear(sid, transcript, "--receipt-budget-ms", "100")
        self.assertEqual(fast["status"], "provisional")
        self.assertEqual(fast["cited_ids"], [])
        upgraded = self._clear(sid, transcript)
        self.assertEqual(upgraded["status"], "scanned")
        self.assertEqual(upgraded["cited_ids"], [memory_id])
        foreign = self._clear(sid, transcript, namespace="project:receipt-foreign")
        self.assertEqual(foreign["acknowledged_ids"], [])
        self.assertEqual(foreign["cited_ids"], [])

        (marker,) = self.tmp.rglob("*.delivery-ended")
        old = time.time() - 3 * 86400
        marker.write_text(json.dumps({"ended_at": old}), encoding="utf8")
        os.utime(marker, (old, old))
        stale_history = marker.with_name("stale-fixture.ack-history")
        stale_history.write_text("{}", encoding="utf8")
        os.utime(stale_history, (old, old))
        stale_temp = marker.with_name(".zmem-receipt-stale-fixture")
        fresh_temp = marker.with_name(".zmem-receipt-fresh-fixture")
        stale_temp.write_text("{}", encoding="utf8")
        fresh_temp.write_text("{}", encoding="utf8")
        os.utime(stale_temp, (old, old))
        live_obligation = marker.with_name("live-fixture.obligations")
        expired_obligation = marker.with_name("expired-fixture.obligations")
        for sidecar, expiry in ((live_obligation, "2099-01-01T00:00:00Z"),
                                (expired_obligation, "2000-01-01T00:00:00Z")):
            sidecar.write_text(json.dumps([{"memory_id": memory_id, "namespace": NAMESPACE,
                "operation": "git stash pop", "expires_at": expiry}]), encoding="utf-8")
            os.utime(sidecar, (old, old))
        stale_obligation_temp = marker.with_name("expired-fixture.obligations.tmp.test")
        stale_obligation_temp.write_text("[]", encoding="utf-8")
        os.utime(stale_obligation_temp, (old, old))
        swept = self._cli("sweep", "--marker-dir", str(marker.parent.parent), "--max-age-days", "1")
        self.assertEqual(swept.returncode, 0, swept.stderr)
        self.assertFalse(marker.exists())
        self.assertFalse(stale_history.exists())
        self.assertFalse(stale_temp.exists())
        self.assertTrue(fresh_temp.exists())
        self.assertTrue(live_obligation.exists())
        self.assertFalse(expired_obligation.exists())
        self.assertFalse(stale_obligation_temp.exists())
        transcript.write_text("", encoding="utf-8")
        self.assertEqual(self._clear(sid, transcript), upgraded)

    def test_oversize_explicit_capture_stays_no_credit(self):
        sid = "oversize-" + uuid.uuid4().hex[:12]
        memory_id = self._acknowledged_id(sid)
        transcript = self.tmp / "large.jsonl"
        first_record = json.dumps({
            "session_id": sid, "timestamp": time.time() + 60,
            "role": "assistant", "content": memory_id,
        }).encode("utf-8")
        transcript.write_bytes(first_record + b"\n" + b"x" * (4 * 1024 * 1024))
        fast = self._clear(sid, transcript, "--receipt-budget-ms", "100")
        self.assertEqual(fast["status"], "provisional")
        result = self._clear(sid, transcript)
        self.assertEqual(result["status"], "not-scanned")
        self.assertEqual(result["cited_ids"], [])
        self.assertNotIn(memory_id, result["cited_ids"])

    def test_non_file_transcript_clears_without_citation_credit(self):
        sid = "directory-source"
        memory_id = self._acknowledged_id(sid)
        result = self._clear(sid, self.tmp)
        self.assertEqual(result["acknowledged_ids"], [memory_id])
        self.assertEqual(result["cited_ids"], [])
        self.assertEqual(self._clear(sid, self.tmp), result)


if __name__ == "__main__":
    unittest.main()
