"""Issue #503 AC24 acceptance check: the per-row STATE REVISION (schema v20).

AC24 (``test_revision_stamp_wins``) -- the owner decision of 2026-11-29
("do the migration now."): every memory row carries a ``state_rev``, an
integer that starts at 0 and rises by EXACTLY 1 every time any code path
changes that row's ``trust_score``, ``confidence``, ``applied_count``,
``violated_count`` or ``tags``.  The store's schema stamp moves from 19 to
20.  The legs, through the REAL ``store.py`` CLI (every store is a
throwaway child-process store; the revision is read back from
``export-jsonl``, the stamp with sqlite3):

  (a) LATER CONTRADICTION, EQUAL COUNTERS -- A holds the row (applied 3,
      violated 0, trust 1.0) and then CONTRADICTS it against another row
      (trust -0.10, NO counter change).  A's export carries the LATER
      revision, so importing it into B must move B's trust onto A's LOWER value.
  (b) LATER SUPPORT LINK, EQUAL COUNTERS -- the same shape with a support
      link (trust +0.05, no counter change): B converges on the HIGHER value.
  (c) REVISION INCREMENTS -- for EVERY state writer (``feedback --applied``,
      ``feedback --violated`` (and its second-violation trust drop),
      ``contradict``, a support link, an ``update`` that dedup-folds onto an
      existing row, and a tag change through the link pass) the affected
      row's ``state_rev`` rises by EXACTLY 1 for that one write.
  (d) NO BUMP FOR NON-STATE WRITES -- a recall (read-only telemetry:
      ``retrieval_count``) and a namespace rekey do NOT move ``state_rev``.
  (e) MIGRATION -- a pre-migration (v19) store opened by the current client
      gets ``state_rev = 0`` on every row and the schema stamp 20; reopening
      changes nothing further.
  (f) AN OLDER CLIENT REFUSES THE NEW STORE -- a client one version behind
      the current one refuses to write the current store and names the
      schema version in the refusal.
  (g) PEER IMPORT NEVER MOVES A LOCAL REVISION -- a peer file naming an
      existing local row id (with a huge ``state_rev``) leaves the local
      row byte-unchanged.
  (h) WIRE VALIDATION -- an exported row with ``state_rev`` -1 or "abc" is
      counted malformed and does not land; an ABSENT ``state_rev`` lands as 0.

(a)-(e), (g) and (h) are RED at base (the column/key does not exist); (f) is
a GREEN guard at base and at head (it holds at every schema version).
Run: python -X utf8 tests/test_audit_state_rev.py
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
NS = "project:audit503-state-rev"
NS_OTHER = "project:audit503-state-rev-other"
ROW_ID = "d4000000-0000-4000-8000-000000000001"
CONTENT = "audit503 state revision row content"
PARTNER_CONTENT = "an unrelated sentence about database migration planning"
# The link-pass neighbour pair: 11 shared tokens, 2 new ones and one new tag
# -> lexical Jaccard 11/15 (above the 0.75 link threshold, below the 0.85
# semantic-dedup band), so the neighbour's TAGS change while its trust does not.
NEIGHBOR_A = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo mike"
NEIGHBOR_B = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo november oscar"

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import); the shared helper restores the originals.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-state-rev-"))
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
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE",
    "ZMEM_QUERY_CONTEXT", "ZMEM_TRANSCRIPT", "ZMEM_TIER0",
    "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_CROSS_PROJECT",
    "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER", "ZMEM_BACKUP_DIR",
    "ZMEM_PROMOTION_REVIEW_DIR", "ZMEM_ALLOW_NEWER_SCHEMA",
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


def _wire_row(**over) -> dict:
    """One wire memory row; ``state_rev`` is EXPLICIT so every fixture
    states its revision relationship."""
    row = {"kind": "memory", "id": ROW_ID, "namespace": NS, "type": "lesson",
           "content": CONTENT, "tags": "", "source_ref": "", "confidence": 0.8,
           "signal": "test", "valid_from": "", "valid_until": "",
           "update_of": "", "taint": "trusted_internal",
           "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "",
           "supersede_reason": "", "merged_from": "", "trust_score": 1.0,
           "applied_count": 3, "violated_count": 0, "state_rev": 0,
           "links": []}
    row.update(over)
    return row


def _summary_line(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        if line.startswith("[zmem] ingest-jsonl:"):
            return line.strip()
    return ""


def _counter(summary: str, name: str):
    """One counter out of the ingest summary line (None when absent)."""
    m = re.search(r"\b%s=(\d+)" % re.escape(name), summary or "")
    return int(m.group(1)) if m else None


class _StateRevCase(unittest.TestCase):
    """AC24 -- the per-row state revision."""

    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-state-rev-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _store(self, tag):
        p = self.dir / tag
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _run(self, tmp, *args):
        return subprocess.run([PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8", env=_child_env(tmp), timeout=300)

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
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        path = self._write(tmp, "seed.jsonl", rows)
        r = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return path

    def _export_rows(self, tmp, name="v.jsonl"):
        """The exported memory rows, keyed by id."""
        out = str(tmp / name)
        r = self._run(tmp, "export-jsonl", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertGreater(os.path.getsize(out), 0, "the export is empty")
        rows = {}
        with open(out, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                obj = json.loads(line)
                if obj.get("kind") == "memory":
                    rows[obj["id"]] = obj
        return rows

    def _rev(self, tmp, row_id, tag):
        """The exported ``state_rev`` (None when the key is absent)."""
        rows = self._export_rows(tmp)
        self.assertIsNotNone(rows.get(row_id), "AC24 (%s): the row must be present in the export" % (tag,))
        return rows[row_id].get("state_rev")

    def _state(self, tmp, row_id=ROW_ID, fields=("trust_score", "applied_count", "violated_count", "confidence", "tags")):
        row = self._q(tmp, "SELECT %s FROM memory WHERE id=?" % ", ".join(fields), (row_id,))
        return dict(zip(fields, row[0])) if row else None

    def _ingest(self, tmp, path, strict=False, trust=None, allow_ns=None):
        args = ["ingest-jsonl", "--in", path]
        if strict:
            args.append("--strict")
        if trust:
            args += ["--trust", trust]
        for ns in (allow_ns or []):
            args += ["--allow-namespace", ns]
        return self._run(tmp, *args)

    def _add(self, tmp, content, tags="", type_="lesson", namespace=NS):
        r = self._run(tmp, "add", "--namespace", namespace, "--type", type_, "--content", content, "--tags", tags, "--signal", "test", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])["id"]

    def _stamp(self, tmp):
        rows = self._q(tmp, "SELECT value FROM meta WHERE key='schema_version'")
        return rows[0][0] if rows else None

    def _stamp_down(self, tmp):
        """Make the store PRE-migration (v19): no state_rev column, stamp 19."""
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            # SQLite refuses to drop a column an index/trigger/view depends
            # on, so those objects go first.  TABLES are never dropped here:
            # the memory table's own CREATE TABLE mentions state_rev, and
            # dropping it would lose the rows (and the columns only the
            # migrations add).
            for typ, name in conn.execute("SELECT type, name FROM sqlite_master WHERE sql LIKE '%state_rev%'").fetchall():
                if typ not in ("index", "trigger", "view"):
                    continue
                if name.startswith("sqlite_autoindex"):
                    continue
                try:
                    conn.execute('DROP %s IF EXISTS "%s"' % (typ, name))
                except sqlite3.OperationalError:
                    pass
            conn.execute("ALTER TABLE memory DROP COLUMN state_rev")
            conn.execute("UPDATE meta SET value='19' WHERE key='schema_version'")
            conn.commit()
        finally:
            conn.close()

    def _expect_rev(self, tmp, row_id, expected, tag, what):
        actual = self._rev(tmp, row_id, tag)
        self.assertEqual(actual, expected, "AC24 (c, %s): the row's state_rev must be %r after %s; the export carries %r" % (tag, expected, what, actual))

    def _contradict(self, tmp, a_id, b_id):
        r = self._run(tmp, "contradict", "--id", a_id, "--id", b_id, "--reason", "audit504 later contradiction")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _supports(self, tmp, a_id, b_id):
        r = self._run(tmp, "links", "--add", "--id", a_id, "--id", b_id, "--relation", "supports", "--reason", "audit504 later support link")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # -- (a) and (b): a later state wins ---------------------------------
    def _later_state_leg(self, tag, start_trust, later_write):
        """B holds the row; A holds the same row and then applies
        ``later_write`` (a trust-only change, NO counter change); A's export
        is imported into B and B's state is read back."""
        a = self._store(tag + "-a")
        b = self._store(tag + "-b")
        self._seed(a, [_wire_row(trust_score=start_trust)])
        self._seed(b, [_wire_row(trust_score=start_trust)])
        partner = self._add(a, PARTNER_CONTENT)
        later_write(a, partner)
        exported = self._export_rows(a)
        self._ingest(b, self._write(b, "later.jsonl", [exported[ROW_ID]]))
        return self._state(b), exported[ROW_ID]

    def test_revision_stamp_wins_later_contradiction(self):
        state, incoming = self._later_state_leg("later-contradiction", 1.0, lambda a, p: self._contradict(a, ROW_ID, p))
        self.assertEqual(incoming.get("trust_score"), 0.9, "AC24 (a): the fixture must show A's row contradicted (trust 1.0 -> 0.90) with NO counter change; the export carries %r" % (incoming.get("trust_score"),))
        self.assertEqual(state["trust_score"], 0.9, "AC24 (a): A's export carries the LATER state revision, so the import must move B's trust onto A's LOWER value (0.90); B holds %r" % (state,))
        self.assertEqual(state["applied_count"], 3, "AC24 (a): the equal counters must survive the merge; B holds %r" % (state,))
        self.assertEqual(state["violated_count"], 0, "AC24 (a): the equal counters must survive the merge; B holds %r" % (state,))

    def test_revision_stamp_wins_later_support(self):
        state, incoming = self._later_state_leg("later-support", 0.8, lambda a, p: self._supports(a, ROW_ID, p))
        self.assertEqual(incoming.get("trust_score"), 0.85, "AC24 (b): the fixture must show A's row supported (trust 0.80 -> 0.85) with NO counter change; the export carries %r" % (incoming.get("trust_score"),))
        self.assertEqual(state["trust_score"], 0.85, "AC24 (b): A's export carries the LATER state revision, so the import must move B's trust onto A's HIGHER value (0.85); B holds %r" % (state,))
        self.assertEqual(state["applied_count"], 3, "AC24 (b): the equal counters must survive the merge; B holds %r" % (state,))

    # -- (c) the revision increments by exactly one per state write -------
    def _one_row_store(self, tag):
        tmp = self._store(tag)
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return tmp, self._add(tmp, CONTENT, tags="alpha")

    def test_revision_stamp_wins_increments_per_state_writer(self):
        # 1. feedback --applied
        tmp, rid = self._one_row_store("rev-feedback-applied")
        r = self._run(tmp, "feedback", "--id", rid, "--applied")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._expect_rev(tmp, rid, 1, "feedback --applied", "one `feedback --applied` write")
        # 2. feedback --violated (and the second violation's trust drop)
        tmp, rid = self._one_row_store("rev-feedback-violated")
        r = self._run(tmp, "feedback", "--id", rid, "--violated")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._expect_rev(tmp, rid, 1, "feedback --violated", "one `feedback --violated` write")
        r = self._run(tmp, "feedback", "--id", rid, "--violated")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._expect_rev(tmp, rid, 2, "feedback --violated", "a second `feedback --violated` write (the trust drop rides the same write)")
        # 3. contradict
        tmp, rid = self._one_row_store("rev-contradict")
        self._contradict(tmp, rid, self._add(tmp, PARTNER_CONTENT))
        self._expect_rev(tmp, rid, 1, "contradict", "one `contradict` write")
        # 4. a support link
        tmp = self._store("rev-support-link")
        self._seed(tmp, [_wire_row(trust_score=0.8)])
        self._supports(tmp, ROW_ID, self._add(tmp, PARTNER_CONTENT))
        self.assertAlmostEqual(self._state(tmp)["trust_score"], 0.85)
        self._expect_rev(tmp, ROW_ID, 1, "support link", "one `links --add --relation supports` write")
        # 5. an update that dedup-folds onto an existing row
        tmp = self._store("rev-update-dedup")
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        keeper = self._add(tmp, "the quick brown fox jumps over the lazy dog", tags="keeper")
        target = self._add(tmp, "a completely different sentence about database migrations", tags="target")
        r = self._run(tmp, "update", "--id", target, "--content", "the quick brown fox jumps over the lazy dog", "--tags", "folded")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        keeper_state = self._state(tmp, keeper)
        self.assertIn("folded", (keeper_state.get("tags") or ""), "AC24 (c, update dedup): the fixture must fold the update onto the keeper row (its tags change); the keeper holds %r" % (keeper_state,))
        self._expect_rev(tmp, keeper, 1, "update dedup", "one `update` that dedup-folds onto the keeper row")
        # 6. a tag change through the link pass (attribute evolution)
        tmp = self._store("rev-link-tag-propagation")
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        neighbour = self._add(tmp, NEIGHBOR_A, tags="sharedtag")
        self._add(tmp, NEIGHBOR_B, tags="sharedtag,newtag")
        neighbour_state = self._state(tmp, neighbour)
        self.assertIn("newtag", (neighbour_state.get("tags") or ""), "AC24 (c, link tag propagation): the fixture must propagate the new row's tag onto the neighbour row; the neighbour holds %r" % (neighbour_state,))
        self._expect_rev(tmp, neighbour, 1, "link tag propagation", "one link pass that changes the neighbour's tags")

    # -- (d) non-state writes do not move the revision --------------------
    def test_revision_stamp_wins_no_bump_for_non_state_writes(self):
        tmp = self._store("rev-non-state")
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rid = self._add(tmp, "the deployment checklist requires two approvals before release", tags="alpha")
        r = self._run(tmp, "recall", "--query", "deployment checklist approvals", "--namespace", NS, "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        telemetry = self._q(tmp, "SELECT retrieval_count, surfaced_count FROM memory WHERE id=?", (rid,))
        self.assertEqual(telemetry[0][0] + telemetry[0][1], 1, "AC24 (d): the fixture must actually bump the recall telemetry (retrieval_count/surfaced_count); the row holds %r" % (telemetry[0],))
        self._expect_rev(tmp, rid, 0, "recall telemetry", "a read-only recall that bumped the telemetry")
        r = self._run(tmp, "rekey-namespace", "--from", NS, "--to", NS_OTHER, "--confirm")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        moved = self._q(tmp, "SELECT namespace FROM memory WHERE id=?", (rid,))
        self.assertEqual(moved[0][0], NS_OTHER, "AC24 (d): the fixture must actually rekey the row; it still lives in %r" % (moved[0][0],))
        self._expect_rev(tmp, rid, 0, "namespace rekey", "a namespace rekey (no state field changed)")

    # -- (e) the migration -------------------------------------------------
    def test_revision_stamp_wins_migrates_a_pre_migration_store(self):
        tmp = self._store("rev-migration")
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rid = self._add(tmp, CONTENT, tags="alpha")
        r = self._run(tmp, "feedback", "--id", rid, "--applied")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._stamp_down(tmp)
        self.assertEqual(self._stamp(tmp), "19", "AC24 (e): precondition -- the store must be v19-shaped before the current client opens it; the stamp is %r" % (self._stamp(tmp),))
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._stamp(tmp), "20", "AC24 (e): opening a pre-migration store must set the schema stamp to 20; the stamp is %r" % (self._stamp(tmp),))
        rows = self._export_rows(tmp)
        self.assertIsNotNone(rows.get(rid), "AC24 (e): the migrated store must still hold its row")
        self.assertEqual(rows[rid].get("state_rev"), 0, "AC24 (e): every row of a pre-migration store must come back with state_rev = 0; the export carries %r" % (rows[rid].get("state_rev"),))
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        again = self._export_rows(tmp)
        self.assertEqual(again[rid].get("state_rev"), 0, "AC24 (e): reopening a migrated store must change nothing further; the export carries %r" % (again[rid].get("state_rev"),))
        self.assertEqual(self._stamp(tmp), "20", "AC24 (e): reopening a migrated store must leave the stamp at 20; the stamp is %r" % (self._stamp(tmp),))

    # -- (f) an older client refuses the new store -------------------------
    def test_revision_stamp_wins_older_client_refuses_the_new_store(self):
        tmp = self._store("rev-older-client")
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        before = self._stamp(tmp)
        script = tmp / "older_client.py"
        script.write_text(
            ("import sys\n"
             "sys.path.insert(0, __SCRIPTS__)\n"
             "import schema_meta as meta, storelib.schema as schema\n"
             "n = meta.SUPPORTED_SCHEMA_VERSION - 1\n"
             "for m in (schema, meta):\n"
             "    m.SUPPORTED_SCHEMA_VERSION = n\n"
             "    m.FORWARD_COMPAT_SCHEMA_VERSION = n\n"
             "try:\n"
             "    schema.connect()\n"
             "except RuntimeError as e:\n"
             "    print('REFUSED: ' + str(e))\n"
             "    raise SystemExit(0)\n"
             "print('ADMITTED')\n"
             "raise SystemExit(3)\n").replace("__SCRIPTS__", repr(str(SCRIPTS_DIR))),
            encoding="utf-8", newline="\n")
        r = subprocess.run([PY, "-X", "utf8", str(script)], cwd=str(REPO_ROOT), capture_output=True, text=True, encoding="utf-8", env=_child_env(tmp), timeout=300)
        self.assertEqual(r.returncode, 0, "AC24 (f): a client one version behind the current one must REFUSE the current store (v%s); the child said %r / %r" % (before, r.stdout, r.stderr))
        self.assertIn("REFUSED", r.stdout, "AC24 (f): the older client must refuse, not admit; the child printed %r" % (r.stdout,))
        self.assertIn("schema_version", r.stdout, "AC24 (f): the refusal must name the schema version; the child printed %r" % (r.stdout,))
        self.assertEqual(self._stamp(tmp), before, "AC24 (f): the refusing client must not modify the store; the stamp moved from %r to %r" % (before, self._stamp(tmp)))

    # -- (g) a peer import never moves a local revision --------------------
    def test_revision_stamp_wins_peer_import_never_moves_a_local_revision(self):
        tmp = self._store("rev-peer")
        self._seed(tmp, [_wire_row(tags="alpha")])
        before = self._state(tmp)
        peer = _wire_row(tags="peer", trust_score=0.1, applied_count=9, violated_count=7, state_rev=9999)
        r = self._ingest(tmp, self._write(tmp, "peer.jsonl", [peer]), trust="untrusted-peer", allow_ns=[NS])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        after = self._state(tmp)
        self.assertEqual(after["trust_score"], before["trust_score"], "AC24 (g): a peer file naming an existing local row must not move the local trust score; before %r, after %r" % (before, after))
        self.assertEqual(after["applied_count"], before["applied_count"], "AC24 (g): a peer file naming an existing local row must not move the local counters; before %r, after %r" % (before, after))
        self.assertEqual(after["tags"], before["tags"], "AC24 (g): a peer file naming an existing local row must not move the local tags; before %r, after %r" % (before, after))
        actual = self._rev(tmp, ROW_ID, "peer import")
        self.assertEqual(actual, 0, "AC24 (g): a PEER import never changes an existing local row's state or its revision; the export carries %r" % (actual,))

    # -- (h) wire validation ------------------------------------------------
    def test_revision_stamp_wins_wire_validation(self):
        for bad, tag in ((-1, "negative"), ("abc", "non-integer")):
            tmp = self._store("rev-wire-" + tag)
            row_id = "d4000000-0000-4000-8000-00000000090%d" % (1 if bad == -1 else 2,)
            r = self._ingest(tmp, self._write(tmp, "bad.jsonl", [_wire_row(id=row_id, state_rev=bad)]))
            summary = _summary_line(r.stdout)
            self.assertEqual(_counter(summary, "malformed"), 1, "AC24 (h): a row whose state_rev is %r is MALFORMED and must not land; the summary says %r" % (bad, summary))
            self.assertEqual(self._q(tmp, "SELECT COUNT(*) FROM memory")[0][0], 0, "AC24 (h): a row whose state_rev is %r must not land; the store holds %r rows" % (bad, self._q(tmp, "SELECT COUNT(*) FROM memory")[0][0]))
        # An ABSENT state_rev is the OLDEST possible state and lands as 0.
        tmp = self._store("rev-wire-absent")
        row = _wire_row()
        row.pop("state_rev")
        r = self._ingest(tmp, self._write(tmp, "absent.jsonl", [row]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self._q(tmp, "SELECT COUNT(*) FROM memory")[0][0], 1, "AC24 (h): a row with an ABSENT state_rev must land (it is the oldest possible state); the store holds %r rows" % (self._q(tmp, "SELECT COUNT(*) FROM memory")[0][0],))
        actual = self._rev(tmp, ROW_ID, "absent state_rev")
        self.assertEqual(actual, 0, "AC24 (h): a row with an ABSENT state_rev must land with state_rev = 0; the export carries %r" % (actual,))


# ---------------------------------------------------------------------------
# Published pytest entry point (flat node id) + the direct-run entry.
# ---------------------------------------------------------------------------
def _run_cases(cases) -> None:
    chunks = []
    failures = 0
    for case_cls, method in cases:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(unittest.TestSuite([case_cls(method)]))
        if not result.wasSuccessful():
            failures += 1
            chunks.append("%s.%s:\n%s" % (case_cls.__name__, method, stream.getvalue()))
    if failures:
        raise AssertionError("%d acceptance leg(s) failed on this tree:\n%s" % (failures, "\n".join(chunks)))


def test_revision_stamp_wins():
    """AC24 (#503) pytest entry point; the spec lives on the _StateRevCase
    legs.  Legs (a)-(e), (g) and (h) are RED at base; (f) is a GREEN guard."""
    _run_cases([
        (_StateRevCase, "test_revision_stamp_wins_later_contradiction"),
        (_StateRevCase, "test_revision_stamp_wins_later_support"),
        (_StateRevCase, "test_revision_stamp_wins_increments_per_state_writer"),
        (_StateRevCase, "test_revision_stamp_wins_no_bump_for_non_state_writes"),
        (_StateRevCase, "test_revision_stamp_wins_migrates_a_pre_migration_store"),
        (_StateRevCase, "test_revision_stamp_wins_older_client_refuses_the_new_store"),
        (_StateRevCase, "test_revision_stamp_wins_peer_import_never_moves_a_local_revision"),
        (_StateRevCase, "test_revision_stamp_wins_wire_validation"),
    ])


if __name__ == "__main__":
    unittest.main()
