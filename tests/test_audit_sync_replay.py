"""Issue #503 acceptance checks: sync import authority and replay convergence.

AC1 (``test_authoritative_history``) -- an authoritative export is the
authority for the state it carries: importing a LATER export must bring the
monotone state (trust_score / applied_count / violated_count / confidence)
and the episode closure FORWARD in the destination store, and replaying an
OLDER snapshot afterwards must not lower any of it nor reopen the episode.
Both the default (legacy) ingest lane and the ``--strict`` lane are driven.

AC2 (``test_authority_and_rollback``) -- the authority GUARD: a malformed
strict import rolls back entirely, a peer file that carries privileged
scoped state is refused as a whole (nothing lands), and a mixed file under
the authoritative trust lands every row it carries (evidence included).  This
check is GREEN at base by design (issue #282's all-or-nothing peer contract
is deliberate); its discrimination comes from mutation probes, not from a
base failure.

Every leg drives the REAL ``store.py`` CLI in child processes against
throwaway stores.  The module pins the store env BEFORE any storelib import;
every child re-pins its own scratch store, so the operator's store is never
touched.

RED at base, GREEN after the fix (AC1); GUARD -- green at base (AC2).

Run: python -X utf8 tests/test_audit_sync_replay.py
"""
from __future__ import annotations
from _future_expiry import future_timestamp

FUTURE_EXPIRY = future_timestamp()

import atexit
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit503-replay"
NS_OTHER = "project:audit503-replay-other"

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-replay-"))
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
FIELDS = ("trust_score", "applied_count", "violated_count", "confidence")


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


def _mem_row(**over) -> dict:
    row = {"kind": "memory", "id": str(uuid.uuid4()), "namespace": NS,
           "type": "lesson", "content": "audit503 row", "tags": "",
           "source_ref": "", "confidence": 0.7, "signal": "test",
           "valid_from": "", "valid_until": "", "update_of": "",
           "taint": "trusted_internal", "ingestion_ts": "2026-11-01T00:00:00Z",
           "superseded_at": "", "supersede_reason": "", "merged_from": "",
           "trust_score": 0.7, "applied_count": 0, "violated_count": 0,
           "links": []}
    row.update(over)
    return row


def _evidence_row() -> dict:
    ev = {"table": "evidence", "id": str(uuid.uuid4()), "session_id": "s1",
          "lane": "claude", "moment": "user_prompt", "kind": "edit",
          "ts": "2026-11-01T08:00:00Z", "excerpt": "audit503 excerpt",
          "ref_path": "x.py", "ref_offset": 0}
    ev["hash"] = hashlib.sha256(
        ("%s|%s|%s" % (ev["kind"], ev["ts"], ev["excerpt"])).encode()).hexdigest()
    return ev


class _StoreCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-leg-"))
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

    def _exec(self, tmp, sql, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            conn.execute(sql, params)
            conn.commit()
        finally:
            conn.close()

    def _write(self, tmp, name, rows) -> str:
        p = tmp / name
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(p)

    def _state(self, tmp, mid):
        row = self._q(tmp, "SELECT %s FROM memory WHERE id=?" % ", ".join(FIELDS), (mid,))
        return dict(zip(FIELDS, row[0])) if row else None

    def _episode(self, tmp, eid):
        row = self._q(tmp, "SELECT ended_at FROM episode WHERE id=?", (eid,))
        return row[0][0] if row else None


class _AuthoritativeHistoryCase(_StoreCase):
    """AC1 -- authoritative history converges forward and never regresses."""

    def _seed_store_a(self, tmp):
        """Store A: two memory rows (one linking to the other) + one OPEN
        episode, seeded through the real ingest lane."""
        self._init(tmp)
        m1 = _mem_row(id="aaaaaaaa-0000-4000-8000-000000000001",
                      content="audit503 convergence row one", trust_score=0.4,
                      applied_count=2, violated_count=0, confidence=0.5,
                      ingestion_ts="2026-11-01T00:00:00Z")
        m2 = _mem_row(id="aaaaaaaa-0000-4000-8000-000000000002",
                      content="audit503 neighbour row two", trust_score=0.6,
                      confidence=0.7, ingestion_ts="2026-11-01T00:01:00Z")
        m1["links"] = [{"dst": m2["id"], "relation": "related", "score": 0.5,
                         "created_at": "2026-11-01T00:00:00Z"}]
        episode = {"kind": "episode", "id": "bbbbbbbb-0000-4000-8000-000000000001",
                   "namespace": NS, "started_at": "2026-11-01T08:00:00Z",
                   "ended_at": "", "summary_memory_id": "", "token_count": 10}
        membership = {"kind": "episode_memory", "episode_id": episode["id"],
                      "memory_id": m1["id"], "added_at": "2026-11-01T08:00:00Z"}
        seed = self._write(tmp, "seed.jsonl", [m1, m2, episode, membership])
        r = self._run(tmp, "ingest-jsonl", "--in", seed)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._episode(tmp, episode["id"]), "",
                         "the seeded episode must start OPEN")
        return m1, episode

    def _leg(self, strict):
        lane = "strict" if strict else "default"
        a = self.dir / ("a-" + lane)
        b = self.dir / ("b-" + lane)
        a.mkdir(parents=True, exist_ok=True)
        b.mkdir(parents=True, exist_ok=True)
        m1, episode = self._seed_store_a(a)
        v1_state = self._state(a, m1["id"])

        # v1 is a REAL export of A.
        v1 = str(a / "v1.jsonl")
        r = self._run(a, "export-jsonl", "--out", v1)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertGreater(os.path.getsize(v1), 0, "the v1 export is empty")

        # A advances: higher counters, higher trust/confidence, the episode
        # closes.
        self._exec(a, "UPDATE memory SET trust_score=0.9, applied_count=5,"
                      " violated_count=1, confidence=0.8 WHERE id=?", (m1["id"],))
        self._exec(a, "UPDATE episode SET ended_at='2026-11-02T09:00:00Z'"
                      " WHERE id=?", (episode["id"],))
        v2_state = self._state(a, m1["id"])
        self.assertEqual(
            v2_state, {"trust_score": 0.9, "applied_count": 5,
                       "violated_count": 1, "confidence": 0.8},
            "the fixture's v2 state must be strictly ahead of its v1 state")
        self.assertEqual(self._episode(a, episode["id"]), "2026-11-02T09:00:00Z")

        # v2 is a REAL export of the advanced A.
        v2 = str(a / "v2.jsonl")
        r = self._run(a, "export-jsonl", "--out", v2)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

        # B ingests v1, then v2, then replays the OLDER v1.
        self._init(b)
        extra = ["--strict"] if strict else []
        r = self._run(b, "ingest-jsonl", "--in", v1, *extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._state(b, m1["id"]), v1_state,
                         "the v1 import must land the v1 state in B")
        self.assertEqual(self._episode(b, episode["id"]), "",
                         "the v1 import must land an OPEN episode in B")
        links_v1 = self._q(b, "SELECT src_id, dst_id, relation FROM memory_link"
                               " WHERE src_id=?", (m1["id"],))
        self.assertEqual(len(links_v1), 1,
                         "the v1 import must land the eligible link in B")

        r = self._run(b, "ingest-jsonl", "--in", v2, *extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        after_v2 = self._state(b, m1["id"])
        self.assertEqual(
            after_v2, v2_state,
            "AC1 (%s lane): importing the NEWER authoritative export must converge the row's trust/counters/confidence on the exported values; B still holds %r instead of %r" % (lane, after_v2, v2_state))
        for field in FIELDS:
            self.assertGreaterEqual(
                after_v2[field], v1_state[field],
                "AC1 (%s lane): the converged %s must never be lower than the v1 value" % (lane, field))
        self.assertEqual(
            self._episode(b, episode["id"]), "2026-11-02T09:00:00Z",
            "AC1 (%s lane): the newer export's CLOSED episode must close the episode in B too" % lane)

        # Replay the OLDER snapshot: nothing may regress.
        r = self._run(b, "ingest-jsonl", "--in", v1, *extra)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        after_replay = self._state(b, m1["id"])
        self.assertEqual(
            after_replay, v2_state,
            "AC1 (%s lane): replaying the OLDER snapshot must not lower any converged value; the row now holds %r instead of %r" % (lane, after_replay, v2_state))
        self.assertEqual(
            self._episode(b, episode["id"]), "2026-11-02T09:00:00Z",
            "AC1 (%s lane): replaying the OLDER snapshot must not reopen the closed episode" % lane)
        self.assertEqual(
            self._q(b, "SELECT src_id, dst_id, relation FROM memory_link"
                      " WHERE src_id=?", (m1["id"],)), links_v1,
            "AC1 (%s lane): replaying the OLDER snapshot must preserve the eligible link rows" % lane)

    def test_authoritative_history_default_lane(self):
        self._leg(strict=False)

    def test_authoritative_history_strict_lane(self):
        self._leg(strict=True)


class _AuthorityAndRollbackCase(_StoreCase):
    """AC2 -- authority + rollback guard."""

    def _peer_leg(self, name, rows, expect_stderr, forbidden=(), seed_rows=()):
        """A peer file carrying one privileged/foreign record.

        The STRICT peer lane is all-or-nothing (issue #282): the file must be
        REFUSED as a whole -- non-zero exit, the refusal named, and NOTHING
        from the file may land.  The DEFAULT lane is the lenient one; there
        the offending record must still not land.  ``forbidden`` is the list
        of (table, key) pairs that must be absent in BOTH lanes."""
        for strict in (False, True):
            lane = "strict" if strict else "default"
            tmp = self.dir / ("%s-%s" % (name, lane))
            tmp.mkdir(parents=True, exist_ok=True)
            self._init(tmp)
            if seed_rows:
                seed = self._write(tmp, "seed.jsonl", list(seed_rows))
                r = self._run(tmp, "ingest-jsonl", "--in", seed)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            path = self._write(tmp, "peer.jsonl", list(rows))
            r = self._run(tmp, "ingest-jsonl", "--in", path, "--trust",
                          "untrusted-peer", "--allow-namespace", NS,
                          *(["--strict"] if strict else []))
            out = (r.stderr or "") + (r.stdout or "")
            if strict:
                self.assertNotEqual(
                    r.returncode, 0,
                    "AC2 (b, %s lane): the peer file carrying %s must be REFUSED as a whole (non-zero exit); rc=%r stdout=%r stderr=%r" % (lane, name, r.returncode, r.stdout[-300:], r.stderr[-300:]))
                self.assertIn(
                    expect_stderr, out,
                    "AC2 (b, %s lane): the refusal for %s must name the refused record class; output=%r" % (lane, name, out[-400:]))
                for row in rows:
                    if row.get("kind") == "memory":
                        self.assertEqual(
                            self._q(tmp, "SELECT id FROM memory WHERE id=?", (row["id"],)), [],
                            "AC2 (b, %s lane): nothing from the refused peer file may land (row %s)" % (lane, row["id"]))
                self.assertEqual(self._q(tmp, "SELECT id FROM evidence"), [],
                                 "AC2 (b, %s lane): no evidence record may land from a refused peer file" % lane)
                self.assertEqual(self._q(tmp, "SELECT id FROM episode"), [],
                                 "AC2 (b, %s lane): no episode record may land from a refused peer file" % lane)
                self.assertEqual(self._q(tmp, "SELECT memory_id FROM memory_expiry"), [],
                                 "AC2 (b, %s lane): no memory_expiry record may land from a refused peer file" % lane)
            for table, key in forbidden:
                if table == "evidence":
                    sql = "SELECT id FROM evidence WHERE id=?"
                elif table == "memory_expiry":
                    sql = "SELECT memory_id FROM memory_expiry WHERE memory_id=?"
                else:
                    sql = "SELECT id FROM memory WHERE id=?"
                self.assertEqual(
                    self._q(tmp, sql, (key,)), [],
                    "AC2 (b, %s lane): the refused %s record %s must not land" % (lane, table, key))

    def test_malformed_strict_rolls_back(self):
        tmp = self.dir / "malformed"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        good = _mem_row(content="audit503 malformed-leg good row")
        bad = {"kind": "memory", "id": str(uuid.uuid4()), "namespace": NS,
               "content": "audit503 malformed-leg bad row",
               "confidence": "not-a-number"}
        path = self._write(tmp, "mal.jsonl", [good, bad])
        before_rows = self._q(tmp, "SELECT id FROM memory")
        before_eps = self._q(tmp, "SELECT id, ended_at FROM episode")
        r = self._run(tmp, "ingest-jsonl", "--in", path, "--strict")
        self.assertNotEqual(
            r.returncode, 0,
            "AC2 (a): a malformed strict import must exit non-zero; rc=%r stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        self.assertEqual(self._q(tmp, "SELECT id FROM memory"), before_rows,
                         "AC2 (a): a malformed strict import must roll back entirely -- the good row must not land")
        self.assertEqual(self._q(tmp, "SELECT id, ended_at FROM episode"), before_eps,
                         "AC2 (a): a malformed strict import must leave the episode table unchanged")
        self.assertEqual(
            self._q(tmp, "SELECT id FROM memory WHERE id=?", (good["id"],)), [],
            "AC2 (a): the good row of a malformed strict import must not land")

    def test_peer_privileged_records_are_refused(self):
        local = _mem_row(id="cccccccc-0000-4000-8000-000000000001",
                         type="state",
                         content="audit503 pre-existing local state row")
        ev = _evidence_row()
        foreign = _mem_row(namespace=NS_OTHER, content="audit503 peer foreign")
        self._peer_leg("peer-evidence",
                       [_mem_row(content="audit503 peer admissible row"), ev],
                       "peer files may not carry",
                       forbidden=[("evidence", ev["id"])])
        self._peer_leg("peer-foreign",
                       [_mem_row(content="audit503 peer admissible row"), foreign],
                       "namespace_not_allowed",
                       forbidden=[("memory", foreign["id"])])
        self._peer_leg("peer-expiry",
                       [_mem_row(content="audit503 peer admissible row"),
                        {"kind": "memory_expiry", "memory_id": local["id"],
                         "inject_until": FUTURE_EXPIRY,
                         "expiry_class": "setting"}],
                       "memory_expiry targets row",
                       forbidden=[("memory_expiry", local["id"])],
                       seed_rows=[local])

    def test_peer_tombstone_flag_combination_is_refused(self):
        tmp = self.dir / "peer-tombstone"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write(tmp, "peer.jsonl",
                           [_mem_row(content="audit503 peer tombstone row",
                                     superseded_at="2026-11-03T00:00:00Z",
                                     supersede_reason="peer tombstone")])
        r = self._run(tmp, "ingest-jsonl", "--in", path, "--trust",
                      "untrusted-peer", "--allow-namespace", NS,
                      "--allow-tombstones")
        self.assertNotEqual(
            r.returncode, 0,
            "AC2 (b): a peer file carrying a tombstone must be refused (non-zero exit); rc=%r stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        self.assertIn("--allow-tombstones", (r.stderr or "") + (r.stdout or ""),
                      "AC2 (b): the tombstone refusal must name the refused flag combination; stderr=%r" % ((r.stderr or "")[-400:]))
        self.assertEqual(self._q(tmp, "SELECT id FROM memory"), [],
                         "AC2 (b): nothing may land from a refused peer tombstone file")

    def test_authoritative_import_of_mixed_file_lands_every_row(self):
        tmp = self.dir / "authoritative"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        local = _mem_row(id="cccccccc-0000-4000-8000-000000000001",
                         type="state",
                         content="audit503 pre-existing local state row")
        r = self._run(tmp, "ingest-jsonl", "--in",
                      self._write(tmp, "seed.jsonl", [local]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        admissible = _mem_row(content="audit503 admissible row")
        foreign = _mem_row(namespace=NS_OTHER, content="audit503 foreign row")
        tombstone = _mem_row(content="audit503 tombstone row",
                             superseded_at="2026-11-03T00:00:00Z",
                             supersede_reason="authoritative tombstone")
        ev = _evidence_row()
        expiry = {"kind": "memory_expiry", "memory_id": local["id"],
                  "inject_until": FUTURE_EXPIRY,
                  "expiry_class": "setting"}
        path = self._write(tmp, "mixed.jsonl",
                           [admissible, ev, foreign, expiry, tombstone])
        r = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(r.returncode, 0,
                         "AC2 (c): the authoritative import of the mixed file must succeed; stdout=%r stderr=%r" % (r.stdout[-300:], r.stderr[-300:]))
        for mid, label in ((admissible["id"], "admissible"),
                           (foreign["id"], "foreign-namespace"),
                           (tombstone["id"], "tombstone")):
            self.assertEqual(
                len(self._q(tmp, "SELECT id FROM memory WHERE id=?", (mid,))), 1,
                "AC2 (c): the authoritative import must land the %s row" % label)
        self.assertEqual(
            len(self._q(tmp, "SELECT id FROM evidence WHERE id=?", (ev["id"],))), 1,
            "AC2 (c): the authoritative import must land the evidence record")
        self.assertEqual(
            len(self._q(tmp, "SELECT memory_id FROM memory_expiry WHERE memory_id=?", (local["id"],))), 1,
            "AC2 (c): the authoritative import must land the memory_expiry record")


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


def test_authoritative_history():
    """AC1 (#503) pytest entry point; the spec lives on the
    _AuthoritativeHistoryCase legs (default lane and --strict lane).
    RED at base, GREEN after the fix."""
    _run_cases([(_AuthoritativeHistoryCase,
                  "test_authoritative_history_default_lane"),
                 (_AuthoritativeHistoryCase,
                  "test_authoritative_history_strict_lane")])


def test_authority_and_rollback():
    """AC2 (#503) pytest entry point; the spec lives on the
    _AuthorityAndRollbackCase legs.  GUARD: green at base by design (issue
    #282's all-or-nothing peer contract is deliberate); its discrimination
    comes from mutation probes, not from a base failure."""
    _run_cases([(_AuthorityAndRollbackCase, "test_malformed_strict_rolls_back"),
                 (_AuthorityAndRollbackCase,
                  "test_peer_privileged_records_are_refused"),
                 (_AuthorityAndRollbackCase,
                  "test_peer_tombstone_flag_combination_is_refused"),
                 (_AuthorityAndRollbackCase,
                  "test_authoritative_import_of_mixed_file_lands_every_row")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
