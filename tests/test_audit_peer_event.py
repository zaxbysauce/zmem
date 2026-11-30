"""Issue #503 AC15 acceptance check: a peer file must not carry event rows.

AC15 (``test_peer_event_withheld``) -- #503 AC2 (``events``) through the
shipped peer surface.  A PEER file (``ingest-jsonl --trust untrusted-peer
--allow-namespace <ns>``) whose ordinary ``kind: memory`` row carries
``type: event`` must NOT land that row.

Legs (all driven through the REAL ``store.py`` CLI in child processes against
throwaway stores):

  (a) the DEFAULT lane -- the event row is ABSENT from the store afterwards,
      the file's OTHER admissible row (a ``fact``) still lands, and the
      command REPORTS the refusal: a non-zero exit, OR a refusal counter
      named in the ingest summary line (the shape this lane already uses for
      its other per-record peer refusals), OR a per-row refusal line on
      stderr that names the refused row;
  (b) the ``--strict`` lane -- the whole file is REFUSED (non-zero exit),
      NOTHING lands (neither row), and stderr names the refusal;
  (c) the CONTRAST leg -- the AUTHORITATIVE import of the same file lands
      BOTH rows, the event row included.

RED at base: the event row lands in BOTH lanes (the orchestrator's
``repro/verify_peer_event.py`` probe: ``legacy rc=0 fact=PRESENT
event=PRESENT`` / ``strict rc=0 fact=PRESENT event=PRESENT``).
GREEN after the fix.

Run: python -X utf8 tests/test_audit_peer_event.py
"""
from __future__ import annotations

import atexit
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit503-peer-event"

# The two rows the peer file carries.  The event row is the refused one; the
# fact row is the file's OTHER admissible row (it must still land).
EVENT_ID = "e5000000-0000-4000-8000-000000000001"
FACT_ID = "f5000000-0000-4000-8000-000000000002"
EVENT_CONTENT = "audit503 peer event row content"
FACT_CONTENT = "audit503 peer fact row content"

# ---------------------------------------------------------------------------
# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
# ---------------------------------------------------------------------------
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-peer-event-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402  (shared pin/restore helper)

_PINNED_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR",
                "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION",
                "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS",
                "ZMEM_PYTHON")
_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
                   "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0",
                   "PYTHONIOENCODING": "utf-8"})
for _k in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS",
           "ZMEM_PYTHON"):
    os.environ.pop(_k, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard; the
#                      wiring census requires it in every test file that
#                      names storelib/store.py -- after the env pin)

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID",
    "ZCODE_SESSION_ID", "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE",
    "ZMEM_QUERY_CONTEXT", "ZMEM_TRANSCRIPT", "ZMEM_TIER0",
    "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_CROSS_PROJECT",
    "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER", "ZMEM_BACKUP_DIR",
    "ZMEM_PROMOTION_REVIEW_DIR",
)
_COUNTER_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)=(\d+)")


def _child_env(tmp: Path) -> dict:
    """A clean child environment pinned at THIS leg's throwaway store."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(tmp / "store.sqlite"),
                "ZMEM_DATA": str(tmp),
                "ZMEM_BACKUP_DIR": str(tmp / "backups"),
                "ZMEM_MODELS_DIR": str(tmp / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def _peer_row(row_id: str, type_: str, content: str) -> dict:
    return {"kind": "memory", "id": row_id, "namespace": NS, "type": type_,
            "content": content, "tags": "", "source_ref": "",
            "confidence": 0.9, "signal": "none",
            "ingestion_ts": "2026-11-01T00:00:00Z"}


class _StoreCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-peer-event-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _run(self, tmp, *args):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, env=_child_env(tmp), timeout=180)

    def _init(self, tmp):
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _q(self, tmp, sql, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _write_peer_file(self, tmp) -> str:
        """The peer file: one ordinary admissible ``fact`` row plus the
        ordinary ``event`` row the peer lane must withhold."""
        path = tmp / "peer.jsonl"
        rows = [_peer_row(FACT_ID, "fact", FACT_CONTENT),
                _peer_row(EVENT_ID, "event", EVENT_CONTENT)]
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(path)

    def _memory_ids(self, tmp):
        return {r[0] for r in self._q(tmp, "SELECT id FROM memory")}


class _PeerEventCase(_StoreCase):
    """AC15 -- the peer lane withholds an ``event`` row."""

    def _peer_ingest(self, tmp, path, strict):
        args = ["ingest-jsonl", "--in", path, "--trust", "untrusted-peer",
                "--allow-namespace", NS]
        if strict:
            args.append("--strict")
        return self._run(tmp, *args)

    def test_default_lane_withholds_the_event_row(self):
        tmp = self.dir / "default"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write_peer_file(tmp)
        r = self._peer_ingest(tmp, path, strict=False)
        out = (r.stdout or "") + (r.stderr or "")

        landed = self._memory_ids(tmp)
        self.assertNotIn(
            EVENT_ID, landed,
            "AC15 (a, default lane): a peer file's `type: event` row must not "
            "land; the store holds %r" % sorted(landed))
        self.assertIn(
            FACT_ID, landed,
            "AC15 (a, default lane): the peer file's OTHER admissible row "
            "(the fact) must still land; the store holds %r" % sorted(landed))

        # The refusal must be REPORTED.  The shape this lane already uses for
        # its per-record peer refusals is a counter in the ingest summary
        # line (namespace_refused / capture_refused / ...); a whole-file
        # refusal is reported by a non-zero exit; a per-row refusal line on
        # stderr names the row it refused.
        refused_counters = [(k, int(v)) for k, v in _COUNTER_RE.findall(r.stdout or "")
                            if k.endswith("refused") and int(v) >= 1]
        reported = (
            r.returncode != 0
            or bool(refused_counters)
            or EVENT_ID in (r.stderr or "")
        )
        self.assertTrue(
            reported,
            "AC15 (a, default lane): the withheld peer event row must be "
            "REPORTED -- a non-zero exit, a refusal counter >= 1 in the "
            "ingest summary, or a stderr refusal naming the row; rc=%r "
            "stdout=%r stderr=%r" % (r.returncode, (r.stdout or "")[-400:],
                                     (r.stderr or "")[-400:]))

    def test_strict_lane_refuses_the_whole_peer_file(self):
        tmp = self.dir / "strict"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write_peer_file(tmp)
        r = self._peer_ingest(tmp, path, strict=True)
        out = (r.stdout or "") + (r.stderr or "")

        self.assertNotEqual(
            r.returncode, 0,
            "AC15 (b, strict lane): a peer file carrying an `event` row must "
            "be REFUSED as a whole (non-zero exit); rc=%r stdout=%r stderr=%r"
            % (r.returncode, (r.stdout or "")[-300:], (r.stderr or "")[-300:]))
        landed = self._memory_ids(tmp)
        self.assertEqual(
            landed, set(),
            "AC15 (b, strict lane): NOTHING from a refused peer file may land; "
            "the store holds %r" % sorted(landed))
        self.assertTrue(
            ("event" in (r.stderr or "").lower()) or (EVENT_ID in (r.stderr or "")),
            "AC15 (b, strict lane): stderr must NAME the refusal; stderr=%r"
            % ((r.stderr or "")[-400:]))
        self.assertTrue(out.strip(), "AC15 (b, strict lane): the refusal must "
                                     "produce output")

    def test_authoritative_import_of_the_same_file_lands_both_rows(self):
        tmp = self.dir / "authoritative"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write_peer_file(tmp)
        r = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(
            r.returncode, 0,
            "AC15 (c, authoritative): the authoritative import of the same "
            "file must succeed; stdout=%r stderr=%r"
            % ((r.stdout or "")[-300:], (r.stderr or "")[-300:]))
        landed = self._memory_ids(tmp)
        self.assertIn(
            FACT_ID, landed,
            "AC15 (c, authoritative): the fact row must land; the store holds "
            "%r" % sorted(landed))
        self.assertIn(
            EVENT_ID, landed,
            "AC15 (c, authoritative): the AUTHORITATIVE import must still "
            "land the event row -- the refusal is a PEER-lane rule, not a "
            "store-wide ban; the store holds %r" % sorted(landed))
        stored = self._q(tmp, "SELECT type FROM memory WHERE id=?", (EVENT_ID,))
        self.assertEqual(
            [r[0] for r in stored], ["event"],
            "AC15 (c, authoritative): the landed event row must keep its type")


# ---------------------------------------------------------------------------
# Published pytest entry point (flat node id) + the direct-run entry.
# ---------------------------------------------------------------------------
def _run_cases(cases) -> None:
    """Run every (case_cls, method) pair and surface ALL failures together."""
    chunks = []
    failures = 0
    for case_cls, method in cases:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.TestSuite([case_cls(method)]))
        if not result.wasSuccessful():
            failures += 1
            chunks.append("%s.%s:\n%s" % (case_cls.__name__, method,
                                          stream.getvalue()))
    if failures:
        raise AssertionError("%d acceptance leg(s) failed on this tree:\n%s"
                             % (failures, "\n".join(chunks)))


def test_peer_event_withheld():
    """AC15 (#503) pytest entry point; the spec lives on the
    _PeerEventCase legs (default lane, --strict lane, authoritative
    contrast).  RED at base, GREEN after the fix."""
    _run_cases([
        (_PeerEventCase, "test_default_lane_withholds_the_event_row"),
        (_PeerEventCase, "test_strict_lane_refuses_the_whole_peer_file"),
        (_PeerEventCase,
         "test_authoritative_import_of_the_same_file_lands_both_rows"),
    ])


if __name__ == "__main__":
    unittest.main()
