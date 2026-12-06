"""Issue #503 AC16 acceptance check: recency, conflict and close-payload
convergence of an authoritative import.

AC16 (``test_trust_recency_and_conflict``) -- #503 AC1 through the REAL
``store.py`` CLI.  A store B holds a row; a store A exports a LATER (or an
OLDER, or an IDENTICAL, or a CONFLICTING) snapshot of that row; importing A's
export into B must follow the recency/conflict rule:

  (a) LATER-LOWER TRUST WITH NEWER COUNTERS -- A's row has MORE applied
      feedback but a LOWER trust score (a contradiction penalty applied
      after more feedback), and A's row carries the LATER STATE REVISION
      (one public write after the seed).  The later revision is what
      converges, so B's row converges on BOTH the counters and the lower
      trust;
  (b) EQUAL COUNTERS -- A's export carries the SAME state revision as B's
      row (an identical replay), so nothing merges and B keeps its own
      trust;
  (c) MONOTONE COUNTERS -- A's export is an OLDER snapshot (its state
      revision is behind B's), so it never lowers local state;
  (d) SAME-ID CONFLICT -- a row with the same id but different
      content/namespace/type is a CONFLICTING identity and is never merged,
      even when it carries the later state revision;
  (e) IDENTICAL REPLAY -- importing a byte-identical export twice leaves the
      store unchanged and the ingest summary line identical on both runs
      (the tallies guard);
  (f) EPISODE CLOSE PAYLOAD -- a later export's CLOSED episode (ended_at +
      token_count + summary_memory_id together) closes B's OPEN episode, and
      a CLOSED episode in B stays closed when an older open snapshot is
      replayed.

(a) and (f) are RED at base; (b), (c), (d) and (e) are GREEN at base (they
are the guard half of the contract).

Run: python -X utf8 tests/test_audit_sync_convergence.py
"""
from __future__ import annotations

import atexit
import io
import json
import os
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
NS = "project:audit503-convergence"
ROW_ID = "c5000000-0000-4000-8000-000000000001"
SUMMARY_ID = "c5000000-0000-4000-8000-000000000002"
EPISODE_ID = "c5000000-0000-4000-8000-000000000003"
CONTENT = "audit503 convergence row content"
STATE_FIELDS = ("trust_score", "applied_count", "violated_count", "confidence")

# ---------------------------------------------------------------------------
# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
# ---------------------------------------------------------------------------
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-convergence-"))
atexit.register(shutil.rmtree, _SCRATCH, ignore_errors=True)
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


def _row(**over) -> dict:
    """One ordinary memory row.  The default state is B's state:
    applied_count=3, violated_count=0, trust_score=1.0, confidence=0.8."""
    row = {"kind": "memory", "id": ROW_ID, "namespace": NS, "type": "lesson",
           "content": CONTENT, "tags": "", "source_ref": "",
           "confidence": 0.8, "signal": "test", "valid_from": "",
           "valid_until": "", "update_of": "", "taint": "trusted_internal",
           "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "",
           "supersede_reason": "", "merged_from": "", "trust_score": 1.0,
           "applied_count": 3, "violated_count": 0, "links": []}
    row.update(over)
    return row


def _episode(ended_at="", token_count=0, summary_memory_id="") -> dict:
    return {"kind": "episode", "id": EPISODE_ID, "namespace": NS,
            "started_at": "2026-11-01T08:00:00Z", "ended_at": ended_at,
            "summary_memory_id": summary_memory_id, "token_count": token_count}


def _membership() -> dict:
    return {"kind": "episode_memory", "episode_id": EPISODE_ID,
            "memory_id": ROW_ID, "added_at": "2026-11-01T08:00:00Z"}


class _StoreCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-convergence-"))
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

    def _write(self, tmp, name, rows) -> str:
        p = tmp / name
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(p)

    def _seed(self, tmp, rows):
        """Seed a throwaway store through the real ingest lane."""
        self._init(tmp)
        path = self._write(tmp, "seed.jsonl", rows)
        r = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return path

    def _export(self, tmp, name):
        out = str(tmp / name)
        r = self._run(tmp, "export-jsonl", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertGreater(os.path.getsize(out), 0, "the export is empty")
        return out

    def _ingest(self, tmp, path, strict=False):
        args = ["ingest-jsonl", "--in", path]
        if strict:
            args.append("--strict")
        r = self._run(tmp, *args)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def _state(self, tmp, row_id=ROW_ID):
        row = self._q(tmp, "SELECT %s FROM memory WHERE id=?"
                      % ", ".join(STATE_FIELDS), (row_id,))
        return dict(zip(STATE_FIELDS, row[0])) if row else None

    def _content(self, tmp, row_id=ROW_ID):
        row = self._q(tmp, "SELECT content, type, namespace FROM memory "
                          "WHERE id=?", (row_id,))
        return tuple(row[0]) if row else None

    def _episode_row(self, tmp):
        row = self._q(tmp, "SELECT ended_at, token_count, summary_memory_id "
                          "FROM episode WHERE id=?", (EPISODE_ID,))
        return tuple(row[0]) if row else None


def _summary_line(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        if line.startswith("[zmem] ingest-jsonl:"):
            return line.strip()
    return ""


class _ConvergenceCase(_StoreCase):
    """AC16 -- recency, conflict and close-payload convergence."""

    def _two_stores(self, name):
        a = self.dir / (name + "-a")
        b = self.dir / (name + "-b")
        a.mkdir(parents=True, exist_ok=True)
        b.mkdir(parents=True, exist_ok=True)
        return a, b

    def _counter_leg(self, tag, strict, a_row, a_write=None, b_write=None):
        """B holds the default row; A holds ``a_row``; A's export is imported
        into B and B's state is read back.

        ``a_write`` / ``b_write`` are optional PUBLIC writes run in the
        respective store after the seed.  They are how a fixture states the
        STATE REVISION relationship between the two rows: the owner decision
        of 2026-11-29 replaced the counter-based recency gate with a
        per-row state revision, so a fixture that wants A to be LATER (or
        OLDER) must say so through a public write."""
        a, b = self._two_stores("counters-" + tag)
        self._seed(a, [a_row])
        if a_write is not None:
            a_write(a)
        self._seed(b, [_row()])
        if b_write is not None:
            b_write(b)
        export = self._export(a, "v.jsonl")
        self._ingest(b, export, strict=strict)
        return self._state(b), self._content(b)

    def _feedback_applied(self, store):
        """One PUBLIC ``feedback --applied`` write: it moves the row's
        state revision forward (and its applied counter)."""
        r = self._run(store, "feedback", "--id", ROW_ID, "--applied")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_later_lower_trust_with_newer_counters_converges(self):
        for strict in (False, True):
            lane = "strict" if strict else "default"
            state, _ = self._counter_leg(
                "newer-" + lane, strict,
                _row(trust_score=0.9, applied_count=4, state_rev=0),
                a_write=self._feedback_applied)
            self.assertEqual(
                state,
                {"trust_score": 0.9, "applied_count": 5, "violated_count": 0,
                 "confidence": 0.8},
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC16 (a, %s lane): A's export carries a LATER state revision "
                "(A's row took one `feedback --applied` write after the "
                "seed) and a LOWER trust score, so the row must converge on "
                "BOTH the counters and the LOWER trust score; B holds %r "
                "instead of trust_score=0.9 / applied_count=5"
                % (lane, state))

    def test_equal_counters_preserve_local_trust(self):
        for strict in (False, True):
            lane = "strict" if strict else "default"
            state, _ = self._counter_leg(
                "equal-" + lane, strict, _row(trust_score=0.5))
            self.assertEqual(
                state,
                {"trust_score": 1.0, "applied_count": 3, "violated_count": 0,
                 "confidence": 0.8},
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC16 (b, %s lane): A's export carries the SAME state "
                "revision as B's row (an identical replay), so nothing "
                "merges and B must keep its own trust score and counters; B "
                "holds %r" % (lane, state))

    def test_monotone_counters_do_not_regress(self):
        for strict in (False, True):
            lane = "strict" if strict else "default"
            state, _ = self._counter_leg(
                "older-" + lane, strict,
                _row(trust_score=0.99, applied_count=2, state_rev=0),
                b_write=self._feedback_applied)
            self.assertEqual(
                state,
                {"trust_score": 1.0, "applied_count": 4, "violated_count": 0,
                 "confidence": 0.8},
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC16 (c, %s lane): A's export is an OLDER snapshot -- its "
                "state revision is behind B's, which took one `feedback "
                "--applied` write after the seed -- so it must not lower B's "
                "counters or trust; B holds %r" % (lane, state))

    def test_same_id_conflict_is_never_merged(self):
        for strict in (False, True):
            lane = "strict" if strict else "default"
            a, b = self._two_stores("conflict-" + lane)
            # The conflicting row carries STRICTLY NEWER counters and a
            # LATER state revision (one public write after the seed), so a
            # merge that ignores the identity would move B's counters and
            # this guard would see it.
            self._seed(a, [_row(content="audit503 conflicting content",
                                 type="fact", applied_count=7,
                                 violated_count=1, trust_score=0.2,
                                 state_rev=0)])
            self._feedback_applied(a)
            self._seed(b, [_row()])
            export = self._export(a, "v.jsonl")
            self._ingest(b, export, strict=strict)
            self.assertEqual(
                self._content(b), (CONTENT, "lesson", NS),
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC16 (d, %s lane): a same-id row with DIFFERENT content and "
                "type is a CONFLICTING identity and must never be merged, "
                "even when it carries the LATER state revision; B holds %r"
                % (lane, self._content(b)))
            self.assertEqual(
                self._state(b),
                {"trust_score": 1.0, "applied_count": 3, "violated_count": 0,
                 "confidence": 0.8},
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC16 (d, %s lane): a conflicting identity must not move B's "
                "counters or trust either; B holds %r"
                % (lane, self._state(b)))

    def test_identical_replay_is_a_no_op(self):
        a, b = self._two_stores("identical")
        self._seed(a, [_row()])
        self._seed(b, [_row()])
        export = self._export(a, "v.jsonl")
        before = self._q(b, "SELECT id, namespace, type, content, tags, "
                             "source_ref, confidence, signal, taint, "
                             "trust_score, applied_count, violated_count, "
                             "ingestion_ts, superseded_at, valid_from, "
                             "valid_until, update_of, merged_from "
                             "FROM memory ORDER BY id")
        first = self._ingest(b, export)
        second = self._ingest(b, export)
        after = self._q(b, "SELECT id, namespace, type, content, tags, "
                            "source_ref, confidence, signal, taint, "
                            "trust_score, applied_count, violated_count, "
                            "ingestion_ts, superseded_at, valid_from, "
                            "valid_until, update_of, merged_from "
                            "FROM memory ORDER BY id")
        self.assertEqual(
            after, before,
            "AC16 (e): importing a byte-identical export must leave the "
            "store unchanged; the row dump changed from %r to %r"
            % (before, after))
        self.assertTrue(
            _summary_line(first.stdout),
            "AC16 (e): the ingest run must print its summary line")
        self.assertEqual(
            _summary_line(second.stdout), _summary_line(first.stdout),
            "AC16 (e): two identical replays must report the SAME summary "
            "line; run 1 said %r and run 2 said %r"
            % (_summary_line(first.stdout), _summary_line(second.stdout)))

    def _episode_leg(self, tag, strict):
        a, b = self._two_stores("episode-" + tag)
        # A's OLDER snapshot: the episode is still OPEN.
        older = self.dir / ("episode-" + tag + "-old")
        older.mkdir(parents=True, exist_ok=True)
        self._seed(older, [_row(), _episode(), _membership()])
        v1 = self._export(older, "v1.jsonl")
        # A's LATER snapshot: the episode is CLOSED with one coherent
        # payload (ended_at + token_count + summary_memory_id).
        closed = _episode(ended_at="2026-11-02T09:00:00Z", token_count=42,
                          summary_memory_id=SUMMARY_ID)
        summary = _row(id=SUMMARY_ID, content="audit503 episode summary row")
        self._seed(a, [_row(), summary, closed, _membership()])
        v2 = self._export(a, "v2.jsonl")
        # B holds the OPEN episode.
        self._seed(b, [_row(), _episode(), _membership()])
        self.assertEqual(
            self._episode_row(b), ("", 0, ""),
            "AC16 (f): the fixture must start with an OPEN episode in B; B "
            "holds %r" % (self._episode_row(b),))
        self._ingest(b, v1, strict=strict)
        self._ingest(b, v2, strict=strict)
        return self._episode_row(b), v1

    def test_episode_close_payload_converges(self):
        for strict in (False, True):
            lane = "strict" if strict else "default"
            row, _ = self._episode_leg("close-" + lane, strict)
            self.assertEqual(
                row, ("2026-11-02T09:00:00Z", 42, SUMMARY_ID),
                "AC16 (f, %s lane): a LATER export's CLOSED episode must close "
                "B's OPEN episode with ONE coherent payload (ended_at, "
                "token_count and summary_memory_id together); B holds %r"
                % (lane, row))

    def test_closed_episode_stays_closed_on_older_replay(self):
        older = self.dir / "episode-replay-old"
        older.mkdir(parents=True, exist_ok=True)
        self._seed(older, [_row(), _episode(), _membership()])
        v1 = self._export(older, "v1.jsonl")
        b = self.dir / "episode-replay-b"
        b.mkdir(parents=True, exist_ok=True)
        closed = _episode(ended_at="2026-11-02T09:00:00Z", token_count=42,
                          summary_memory_id=SUMMARY_ID)
        summary = _row(id=SUMMARY_ID, content="audit503 episode summary row")
        self._seed(b, [_row(), summary, closed, _membership()])
        self.assertEqual(
            self._episode_row(b), ("2026-11-02T09:00:00Z", 42, SUMMARY_ID),
            "AC16 (f): the fixture must start with a CLOSED episode in B; B "
            "holds %r" % (self._episode_row(b),))
        self._ingest(b, v1)
        self.assertEqual(
            self._episode_row(b), ("2026-11-02T09:00:00Z", 42, SUMMARY_ID),
            "AC16 (f): replaying an OLDER open snapshot must not reopen or "
            "un-close B's episode; B holds %r" % (self._episode_row(b),))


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


def test_trust_recency_and_conflict():
    """AC16 (#503) pytest entry point; the spec lives on the
    _ConvergenceCase legs (recency, conflict, identical replay, episode
    close payload).  Legs (a) and (f) are RED at base; (b), (c), (d) and (e)
    are GREEN guard legs."""
    _run_cases([
        (_ConvergenceCase,
         "test_later_lower_trust_with_newer_counters_converges"),
        (_ConvergenceCase, "test_equal_counters_preserve_local_trust"),
        (_ConvergenceCase, "test_monotone_counters_do_not_regress"),
        (_ConvergenceCase, "test_same_id_conflict_is_never_merged"),
        (_ConvergenceCase, "test_identical_replay_is_a_no_op"),
        (_ConvergenceCase, "test_episode_close_payload_converges"),
        (_ConvergenceCase,
         "test_closed_episode_stays_closed_on_older_replay"),
    ])


if __name__ == "__main__":
    unittest.main()
