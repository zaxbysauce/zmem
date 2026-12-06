"""Issue #503 AC26 acceptance check: ONE LOGICAL WRITE = ONE STATEMENT = +1.

The per-row STATE REVISION (schema v20, plan 3-U) rises by EXACTLY 1 every
time a code path changes a row's ``trust_score``, ``confidence``,
``applied_count``, ``violated_count`` or ``tags``.  At the anchor the plan
named TWO compound writers that issued TWO UPDATEs on the SAME row, so an
unfolded implementation rose by 2 and let an OLDER snapshot win the merge.
Upstream #509 (merged before this change) removed the trust charge from the
automatic link pass, which leaves ONE compound writer (leg b) and turns the
link pass into a single write (leg a).  Every store here is a
throwaway child-process store; the revision is read from its ``memory``
table.

  (a) LINK + TAG PROPAGATION -- ``store.py add`` a row that links to an
      existing neighbour by an automatic ``contradicts`` relation (the rows
      disagree on negation polarity) and whose tags propagate into it.  AMENDED
      at the rebase onto main ``c8ef40fb``: upstream #509 made an automatic
      contradiction INFERRED -- recorded with a ``pending`` authority row and
      NO trust event on either endpoint -- so this pass no longer has a trust
      charge to fold: the neighbour receives ONE tags UPDATE and nothing else.
      The neighbour's revision must rise by EXACTLY 1 with its merged tags
      correct, its trust UNCHANGED and the authority row ``pending``; the NEW
      row's revision must not move at all (the pass writes none of its watched
      fields).  This leg is therefore a single-write guard, NOT the compound
      trust-and-tags witness: that witness is leg (b), the only compound writer
      left after upstream's change (mutation M5, which re-splits it, is killed
      there).  A pass that re-introduces a trust charge here, or that splits
      the tag merge, fails this leg.
  (b) EPISODE CLOSE, dedup-into-member -- ``store.py episode-close
      --summary`` whose generated summary dedups INTO an existing MEMBER:
      the dedup fold (its metadata UPDATE and the support trust delta) plus
      a SECOND tags UPDATE that adds the ``episode-summary`` marker -> more
      than +1.  The member's revision must rise by EXACTLY 1 and it must
      carry the marker, the summary's merged tags, the corroboration trust
      delta and the fold's own metadata.
  (g) GUARD -- a write that touches NONE of the five watched fields (a
      tombstone) must NOT move the revision: this kills a trigger that fires
      on every UPDATE of the row instead of the five watched columns.
  (h) DATABASE ENFORCEMENT -- the revision is raised by the DATABASE, not by
      each writer: with the store built through public commands, the SQLite
      file is opened directly (read-write, committed) and a raw ``UPDATE``
      of each watched column raises that row's revision by EXACTLY 1; an
      explicit revision write moves it by EXACTLY 1 (no double count), an
      ABSOLUTE explicit revision write lands as written (the trigger must
      not overwrite it), and so does a statement that changes a watched
      column AND sets the revision.  No product writer is involved, so a
      no-op trigger plus
      per-writer bumps -- which passes (a), (b), (g) and (i) -- fails here.
  (i) NON-MEMBER DEDUP GUARD -- a summary that folds into a row that is NOT
      a member of the episode being closed leaves that row UNMARKED (no
      ``episode-summary`` tag: the marker rides the folded UPDATE only when
      the dedup target IS a member) and gives it the ordinary dedup fold
      only -- its revision rises by EXACTLY 1.

Legs (b) and (i) pin the deterministic, model-free embedding profile
``ZMEM_EMBED_PROFILE=fake``: without an embedding the write path only folds
EXACT-normalized-equal content, which the summary's ``- `` bullet prefix
can never be.  (a), (b), (g), (h) and (i) are RED at base (the ``state_rev``
surface does not exist yet) and GREEN after the fix.

Run: python -X utf8 tests/test_audit_state_rev_compound.py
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
NS = "project:audit503-state-rev-compound"
NS_OTHER = "project:audit503-state-rev-compound-other"
MEMBER_ID = "d4000000-0000-4000-8000-00000000c001"
# The link-pass neighbour pair: 11 shared content tokens, one new one
# ("never") and one new tag ("beta") -> lexical Jaccard 11/14 = 0.786 (above
# the 0.75 link threshold, below the 0.85 dedup threshold); the rows
# disagree on negation polarity, so the link is an automatic "contradicts"
# (inferred, uncharged).
NEIGHBOR_CONTENT = ("alpha bravo charlie delta echo foxtrot golf hotel india "
                    "juliet kilo mike")
NEW_CONTENT = ("alpha bravo charlie delta echo foxtrot golf hotel india "
               "juliet kilo never")
# The episode member: ONE sentence, so the summary quotes it back.
MEMBER_CONTENT = ("the deployment checklist requires two approvals before "
                  "release.")
WATCHED = ("trust_score", "confidence", "applied_count", "violated_count",
           "tags")

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import); the shared helper restores the originals.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-state-rev-compound-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402  (shared pin/restore helper)

_PINNED_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR",
                "ZMEM_MODELS_DIR", "ZMEM_MODEL_AUTODOWNLOAD",
                "PYTHONIOENCODING", "ZMEM_SESSION", "ZMEM_SESSION_ID",
                "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON")
_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)
    shutil.rmtree(_SCRATCH, ignore_errors=True)


os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
                   "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8"})
for _k in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0",
           "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_k, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard; the
#                      wiring census requires it in every test file that
#                      names storelib/store.py -- after the env pin)

_STRIP_ENV = (
    "ZMEM_STORE ZMEM_DATA ZMEM_HOME ZMEM_NAMESPACE ZMEM_HOST "
    "ZMEM_PROJECT_DIR CLAUDE_PROJECT_DIR ZCODE_PROJECT_DIR ZMEM_SESSION "
    "ZMEM_SESSION_ID CLAUDE_SESSION_ID ZCODE_SESSION_ID ZMEM_INJECT "
    "ZMEM_INJECT_TOKEN_BUDGET ZMEM_MODEL_AUTODOWNLOAD ZMEM_MODELS_DIR "
    "ZMEM_EMBED_PROFILE ZMEM_QUERY_CONTEXT ZMEM_TRANSCRIPT ZMEM_TIER0 "
    "ZMEM_SKILLS_DIRS ZMEM_PYTHON ZMEM_CROSS_PROJECT ZMEM_REMOTE_URL "
    "ZMEM_CROSS_ENCODER ZMEM_BACKUP_DIR ZMEM_PROMOTION_REVIEW_DIR "
    "ZMEM_ALLOW_NEWER_SCHEMA").split()


def _child_env(tmp: Path, *, fake_embeddings: bool = False) -> dict:
    """A clean child environment pinned at THIS leg's throwaway store.
    ``fake_embeddings`` selects the repo's deterministic, model-free
    embedding profile."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(tmp / "store.sqlite"),
                "ZMEM_DATA": str(tmp),
                "ZMEM_BACKUP_DIR": str(tmp / "backups"),
                "ZMEM_MODELS_DIR": str(tmp / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0",
                "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1",
                "PYTHONDONTWRITEBYTECODE": "1"})
    if fake_embeddings:
        env["ZMEM_EMBED_PROFILE"] = "fake"
    return env


class _CompoundWriteCase(unittest.TestCase):
    """AC26 -- ONE LOGICAL WRITE = ONE STATEMENT = +1."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-state-rev-compound-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _run(self, tmp, *args, fake_embeddings: bool = False):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, encoding="utf-8",
            env=_child_env(tmp, fake_embeddings=fake_embeddings), timeout=300)

    def _q(self, tmp, sql, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _init(self, tag, *, fake_embeddings: bool = False):
        tmp = self.dir / tag
        tmp.mkdir(parents=True, exist_ok=True)
        r = self._run(tmp, "init", fake_embeddings=fake_embeddings)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return tmp

    def _add(self, tmp, content, tags="", namespace=NS,
             fake_embeddings: bool = False):
        r = self._run(tmp, "add", "--namespace", namespace, "--type", "lesson",
                      "--content", content, "--tags", tags, "--signal", "test",
                      "--json", fake_embeddings=fake_embeddings)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])["id"]

    def _state(self, tmp, row_id):
        fields = WATCHED + ("retrieval_count", "merged_from", "superseded_at")
        rows = self._q(tmp, "SELECT %s FROM memory WHERE id=?"
                       % ", ".join(fields), (row_id,))
        return dict(zip(fields, rows[0])) if rows else None

    # Every leg's assertion carries its AC26 tag and the OBSERVED value.
    def _eq(self, actual, expected, tag, what, places=None):
        msg = "AC26 (%s): %s; the store holds %r" % (tag, what, actual)
        if places is None:
            self.assertEqual(actual, expected, msg)
        else:
            self.assertAlmostEqual(actual, expected, places=places, msg=msg)

    def _in(self, member, container, tag, what, absent=False):
        msg = "AC26 (%s): %s; the store holds %r" % (tag, what, container)
        if absent:
            self.assertNotIn(member, container, msg)
        else:
            self.assertIn(member, container, msg)

    def _require_rev_surface(self, tmp, tag):
        """Preconditions: the revision column exists AND the revision is
        raised by a DB-enforced, self-guarded trigger on the memory table
        (3-U; 3-U' was rejected).  Leg (h) proves it behaviourally."""
        cols = [c[1] for c in self._q(tmp, "PRAGMA table_info(memory)")]
        self.assertTrue("state_rev" in cols,
                        "AC26 (%s): every memory row must carry the per-row "
                        "state revision column `state_rev`; the memory "
                        "table has %r" % (tag, cols))
        rows = self._q(tmp, "SELECT name, sql FROM sqlite_master WHERE "
                           "type='trigger' AND tbl_name='memory'")
        guarded = [n for n, sql in rows
                   if "state_rev" in (sql or "").lower()
                   and re.search(r"old\W*state_rev", (sql or "").lower())
                   and re.search(r"new\W*state_rev", (sql or "").lower())]
        self.assertTrue(guarded,
            "AC26 (%s): the state revision must be raised by a DB-enforced "
            "trigger on the memory table that guards itself (WHEN "
            "NEW.state_rev = OLD.state_rev), never by each writer; the "
            "triggers are %r" % (tag, [r[0] for r in rows]))

    def _tag_set(self, tags):
        """The tags as a SET of tokens: "alphabetag" must not satisfy "alpha"."""
        return {t.strip() for t in (tags or "").split(",") if t.strip()}

    def _rev(self, tmp, row_id):
        rows = self._q(tmp, "SELECT state_rev FROM memory WHERE id=?", (row_id,))
        self.assertTrue(rows, "AC26: the row %s must still be in the store"
                        % (row_id,))
        return rows[0][0]

    def _expect_rev(self, tmp, row_id, expected, tag, what):
        self._eq(self._rev(tmp, row_id), expected, tag,
                 "%s must move the row's state_rev to %r" % (what, expected))

    def _sql_write(self, tmp, sql, params=()):
        """ONE raw UPDATE on the fixture's own store (no writer involved)."""
        conn = sqlite3.connect(str(tmp / "store.sqlite"), timeout=30)
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()

    def _episode_close(self, tmp, member_ids):
        """Open an episode, attach the members, close it WITH a summary."""
        r = self._run(tmp, "episode-open", "--namespace", NS, "--json",
                      fake_embeddings=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        eid = json.loads(r.stdout.strip().splitlines()[-1])["id"]
        for mid in member_ids:
            r = self._run(tmp, "episode-add", "--episode", eid, "--memory",
                          mid, "--json", fake_embeddings=True)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self._run(tmp, "episode-close", "--episode", eid, "--summary",
                      "--json", fake_embeddings=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_link_tag_propagation(self):
        tmp = self._init("compound-link")
        neighbour = self._add(tmp, NEIGHBOR_CONTENT, tags="alpha")
        self._require_rev_surface(tmp, "a")
        before = self._state(tmp, neighbour)
        self._eq(before["trust_score"], 1.0, "a",
                 "the neighbour must start at trust 1.0", places=9)
        self._eq(before["tags"], "alpha", "a",
                 "the neighbour must start with the single tag 'alpha'")
        rev_before = self._rev(tmp, neighbour)
        self._eq(rev_before, 0, "a",
                 "a fresh row must start at revision 0")
        # AMENDED (CHECK_WRONG, rebase onto main c8ef40fb): upstream #509 made an
        # AUTOMATIC contradiction INFERRED -- the edge is recorded and its
        # authority row left 'pending'; no trust is charged on either endpoint
        # until it is confirmed. The fold under test is therefore the tag merge
        # alone, and this leg pins BOTH halves of that rule.
        new_id = self._add(tmp, NEW_CONTENT, tags="alpha,beta")
        relations = [r[0] for r in self._q(
            tmp, "SELECT relation FROM memory_link WHERE src_id=? AND "
                 "dst_id=?", (new_id, neighbour))]
        self._in("contradicts", relations, "a",
                 "the fixture must create an automatic contradiction link")
        self._eq(self._q(
            tmp, "SELECT state FROM contradiction_authority WHERE a=? AND b=?",
            tuple(sorted((new_id, neighbour))))[0][0], "pending", "a",
            "an automatic contradiction must be recorded as PENDING authority "
            "(inferred: uncharged until confirmed)")
        after = self._state(tmp, neighbour)
        self._eq(after["trust_score"], 1.0, "a",
                 "the neighbour's trust must be UNCHANGED: an inferred "
                 "contradiction carries no trust event", places=9)
        neighbour_tags = self._tag_set(after["tags"])
        self._in("beta", neighbour_tags, "a",
                 "the neighbour's tags must carry the propagated tag 'beta'")
        self._in("alpha", neighbour_tags, "a",
                 "the neighbour's own tag must survive the merge")
        self._expect_rev(tmp, neighbour, rev_before + 1, "a",
            "ONE logical write (the link pass: the neighbour's tag merge)")
        # The NEW row's own endpoint: the pass writes none of its watched
        # fields, so its revision does not move at all.
        new_state = self._state(tmp, new_id)
        self._eq(new_state["trust_score"], 1.0, "a",
                 "the new row must carry no trust event for an inferred "
                 "contradiction", places=9)
        self._expect_rev(tmp, new_id, 0, "a",
            "the NEW row's own endpoint (no state write in the link pass)")

    # -- (b) episode close, dedup into a member -------------------------
    def test_episode_close_dedup(self):
        tmp = self._init("compound-episode", fake_embeddings=True)
        seed = tmp / "member.jsonl"
        wire = {"kind": "memory", "id": MEMBER_ID, "namespace": NS,
                "type": "lesson", "content": MEMBER_CONTENT, "tags": "alpha",
                "source_ref": "", "confidence": 0.8, "signal": "test",
                "valid_from": "", "valid_until": "", "update_of": "",
                "taint": "trusted_internal",
                "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "",
                "supersede_reason": "", "merged_from": "", "trust_score": 0.5,
                "applied_count": 0, "violated_count": 0, "links": []}
        with open(seed, "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(wire, ensure_ascii=False) + "\n")
        r = self._run(tmp, "ingest-jsonl", "--in", str(seed),
                      fake_embeddings=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self._eq(self._q(tmp, "SELECT COUNT(*) FROM memory")[0][0], 1, "b",
                 "the fixture's member row must land exactly once")
        self._require_rev_surface(tmp, "b")
        before = self._state(tmp, MEMBER_ID)
        self._eq(before["trust_score"], 0.5, "b",
                 "the member must start at trust 0.50 (so the fold's "
                 "corroboration delta is observable)", places=9)
        rev_before = self._rev(tmp, MEMBER_ID)
        self._eq(rev_before, 0, "b", "a fresh row must start at revision 0")
        closed = self._episode_close(tmp, [MEMBER_ID])
        self._eq(closed.get("summary_memory_id"), MEMBER_ID, "b",
                 "the fixture must force the generated summary to dedup INTO "
                 "the member (the episode must pin the MEMBER as its summary)")
        after = self._state(tmp, MEMBER_ID)
        member_tags = self._tag_set(after["tags"])
        self._in("episode-summary", member_tags, "b",
                 "the member must carry the `episode-summary` marker the "
                 "close path writes")
        for tag in ("summary", "episode"):
            self._in(tag, member_tags, "b",
                     "the member must carry the summary's own merged tag %r"
                     % (tag,))
        self._in("alpha", member_tags, "b",
                 "the member's own tag must survive the fold")
        self._eq(after["trust_score"], before["trust_score"] + 0.05, "b",
                 "the member must carry the fold's corroboration trust delta "
                 "(+0.05)", places=9)
        self._eq(after["retrieval_count"], before["retrieval_count"] + 1, "b",
                 "the member must carry the fold's own metadata (its "
                 "retrieval_count advances by exactly 1)")
        self._expect_rev(tmp, MEMBER_ID, rev_before + 1, "b",
            "ONE logical write (the summary fold: its metadata, its "
            "corroboration trust delta AND the `episode-summary` marker)")

    def test_non_state_write_is_not_counted(self):
        tmp = self._init("compound-guard")
        row_id = self._add(tmp, MEMBER_CONTENT, tags="alpha")
        self._require_rev_surface(tmp, "g")
        rev_before = self._rev(tmp, row_id)
        self._eq(rev_before, 0, "g", "a fresh row must start at revision 0")
        # A tombstone touches superseded_at / valid_until / supersede_reason
        # -- NONE of the five watched columns.
        r = self._run(tmp, "supersede", "--id", row_id, "--reason",
                      "AC26 guard: a write that touches no watched field")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        tombstoned = self._state(tmp, row_id)
        self.assertTrue(tombstoned["superseded_at"],
            "AC26 (g): the fixture must actually tombstone the row; it "
            "holds %r" % (tombstoned,))
        self._expect_rev(tmp, row_id, rev_before, "g",
            "a write that touches NONE of %s (a tombstone)" % (WATCHED,))

    # -- (h) the revision is raised by the DATABASE -------------------
    def test_database_enforcement(self):
        tmp = self._init("compound-db")
        row_id = self._add(tmp, MEMBER_CONTENT, tags="alpha")
        self._require_rev_surface(tmp, "h")
        rev_before = self._rev(tmp, row_id)
        self._eq(rev_before, 0, "h", "a fresh row must start at revision 0")
        # (h1) a raw UPDATE of a watched column -- NO writer is involved.
        self._sql_write(tmp, "UPDATE memory SET trust_score = "
                             "trust_score - 0.01 WHERE id=?", (row_id,))
        self._expect_rev(tmp, row_id, rev_before + 1, "h1",
            "a raw UPDATE of trust_score (no product writer involved)")
        # (h2) the same for each of the other four watched columns.
        for sql, what in (
                ("UPDATE memory SET confidence = 0.5 WHERE id=?", "confidence"),
                ("UPDATE memory SET applied_count = applied_count + 1 WHERE id=?",
                 "applied_count"),
                ("UPDATE memory SET violated_count = violated_count + 1 WHERE id=?",
                 "violated_count"),
                ("UPDATE memory SET tags = tags || ',extra' WHERE id=?",
                 "tags")):
            before = self._rev(tmp, row_id)
            self._sql_write(tmp, sql, (row_id,))
            self._expect_rev(tmp, row_id, before + 1, "h2",
                "a raw UPDATE of %s (no product writer involved)" % (what,))
        # (h3) an explicit revision write is NOT double counted...
        before = self._rev(tmp, row_id)
        self._sql_write(tmp, "UPDATE memory SET state_rev = state_rev + 1 "
                             "WHERE id=?", (row_id,))
        self._expect_rev(tmp, row_id, before + 1, "h3",
            "an explicit revision write (it must not be double counted)")
        # ...an ABSOLUTE explicit revision write that rides the SAME
        # statement as a watched column must land as written...
        self._sql_write(tmp, "UPDATE memory SET tags = tags || ',abs', "
                             "state_rev = 4242 WHERE id=?", (row_id,))
        self._expect_rev(tmp, row_id, 4242, "h3",
            "an absolute explicit revision write in the same statement as a "
            "watched column (the trigger must not overwrite it)")
        # ...and a statement that changes a watched column AND sets the
        # revision in the SAME UPDATE moves it by exactly 1 as well.
        before = self._rev(tmp, row_id)
        self._sql_write(tmp, "UPDATE memory SET tags = tags || ',same', "
                             "state_rev = state_rev + 1 WHERE id=?", (row_id,))
        self._expect_rev(tmp, row_id, before + 1, "h3",
            "one statement that changes a watched column AND sets the "
            "revision (it must not be double counted)")

    # -- (i) a summary that folds into a NON-member stays unmarked --
    def test_non_member_dedup_is_unmarked(self):
        tmp = self._init("compound-nonmember", fake_embeddings=True)
        # The member lives in ANOTHER namespace; the row in the episode's
        # namespace carries the same content, so the generated summary folds
        # into THAT row -- a NON-member.
        member = self._add(tmp, MEMBER_CONTENT, tags="alpha",
                           namespace=NS_OTHER, fake_embeddings=True)
        nonmember = self._add(tmp, MEMBER_CONTENT, tags="beta",
                              fake_embeddings=True)
        self._require_rev_surface(tmp, "i")
        rev_before = self._rev(tmp, nonmember)
        self._eq(rev_before, 0, "i", "a fresh row must start at revision 0")
        closed = self._episode_close(tmp, [member])
        self._eq(closed.get("summary_memory_id"), "", "i",
                 "the fixture must make the summary fold into the NON-member "
                 "(the episode must pin no summary row)")
        after = self._state(tmp, nonmember)
        target_tags = self._tag_set(after["tags"])
        self._in("episode-summary", target_tags, "i",
            "a summary that folds into a NON-member must leave that row "
            "UNMARKED (the `episode-summary` marker rides the folded UPDATE "
            "only when the dedup target is a member of the episode closed)",
            absent=True)
        for tag in ("beta", "summary", "episode"):
            self._in(tag, target_tags, "i",
                     "the non-member must keep the ordinary dedup fold's tags "
                     "(its own %r plus the summary's)" % (tag,))
        self._expect_rev(tmp, nonmember, rev_before + 1, "i",
            "ONE logical write (the ordinary dedup fold into the non-member)")
        # The member itself is untouched by a fold that landed elsewhere.
        member_state = self._state(tmp, member)
        self._eq(self._tag_set(member_state["tags"]), {"alpha"}, "i",
                 "the member must keep its own tags")
        self._expect_rev(tmp, member, 0, "i",
            "nothing (the summary folded into another row)")


# ---------------------------------------------------------------------------
# Published pytest entry point (flat node id) + the direct-run entry.
# ---------------------------------------------------------------------------
def _run_cases(cases) -> None:
    """Run every leg in one process; report ALL failures, not the first."""
    chunks = []
    for case_cls, method in cases:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.TestSuite([case_cls(method)]))
        if not result.wasSuccessful():
            chunks.append("%s.%s:\n%s" % (case_cls.__name__, method,
                                          stream.getvalue()))
    if chunks:
        raise AssertionError("%d acceptance leg(s) failed:\n%s"
                             % (len(chunks), "\n".join(chunks)))


def test_compound_write_is_one_revision():
    """AC26 (#503) pytest entry point; the spec lives on the
    _CompoundWriteCase legs (a), (b), (g), (h) and (i) -- RED at base
    (the state_rev surface does not exist yet), GREEN after the fix."""
    _run_cases([(_CompoundWriteCase, m) for m in (
        "test_link_tag_propagation",
        "test_episode_close_dedup",
        "test_non_state_write_is_not_counted",
        "test_database_enforcement",
        "test_non_member_dedup_is_unmarked",
    )])


if __name__ == "__main__":
    unittest.main()
