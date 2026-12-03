"""Issue #503 AC21 acceptance check: the convergence EDGES of an authoritative
import (state revisions, identity conflicts, replay, the tag set + rebuild).

AC21 (``test_replay_identity_and_vectors``) -- #503 AC1 through the REAL
``store.py`` CLI.  Two stores: A (the exporter) and B (the importer) hold
rows under the SAME id; A's export is imported into B and B's live rows are
read back:

  (a) THE STATE REVISION DECIDES -- the counter vector no longer decides
      anything (B holds ``applied_count=0 / violated_count=2``, A's export
      ``applied_count=2 / violated_count=0`` -- the vectors DIVERGE):
      (a1) at the SAME state revision nothing merges (an identical replay),
      (a2) at a LATER state revision the later state wins -- the local row
      takes the incoming trust, counters and revision (trust goes DOWN);
  (b) NAMESPACE-ONLY CONFLICT -- same id, same content and type, a DIFFERENT
      namespace: B's row must stay byte-unchanged;
  (c) TYPE-ONLY CONFLICT -- same id, same content, a different ``type``:
      B's row must stay byte-unchanged;
  (d) STRICT IDENTICAL REPLAY -- the same file imported twice with
      ``--strict`` prints the SAME summary line both times; rows unchanged;
  (e) THE TAG SET + ENTITY REBUILD -- A's export carries a NEW tag and the
      LATER state revision (so the merge is allowed by the revision rule):
      the LATER state's tag set REPLACES the local one (B's local-only tag
      must NOT survive the merge), and the tag-derived structures must be
      REBUILT the way the dedup merge rebuilds them (``relink_memory``), so
      the NEW tag is observable through ``get`` / ``entity-list``.

The state revision is the owner decision of 2026-11-29 ("do the migration
now."): it replaced the counter-based recency gate.  (a2), (b), (c) and (e)
are RED at the current base; (a1) and (d) are GREEN guard legs.

Run: python -X utf8 tests/test_audit_convergence_edges.py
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
NS = "project:audit503-convergence-edges"
NS_OTHER = "project:audit503-convergence-edges-other"
ROW_ID = "c5100000-0000-4000-8000-000000000001"
CONTENT = "audit503 convergence edge row content"
TAGS_LOCAL = "alpha"
TAGS_NEW = "alpha,beta"
# The (e) fixture: B's LOCAL tag set carries a tag A never had ("gamma"),
# so a wholesale replacement and a tag UNION produce DIFFERENT rows.
TAGS_LOCAL_ONLY = "alpha,gamma"

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import); the shared helper restores the ORIGINAL
# values at module teardown.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-convergence-edges-"))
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
#                      wiring census requires it in every storelib test file)

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE",
    "ZMEM_QUERY_CONTEXT", "ZMEM_TRANSCRIPT", "ZMEM_TIER0",
    "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_CROSS_PROJECT",
    "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER", "ZMEM_BACKUP_DIR",
    "ZMEM_PROMOTION_REVIEW_DIR",
)

_ROW_COLUMNS = ("namespace", "type", "content", "tags", "source_ref",
                "confidence", "trust_score", "applied_count", "violated_count",
                "ingestion_ts")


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
    """One ordinary memory row (the default is B's local state)."""
    row = {"kind": "memory", "id": ROW_ID, "namespace": NS, "type": "lesson",
           "content": CONTENT, "tags": TAGS_LOCAL, "source_ref": "",
           "confidence": 0.8, "signal": "test", "valid_from": "",
           "valid_until": "", "update_of": "", "taint": "trusted_internal",
           "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "",
           "supersede_reason": "", "merged_from": "", "trust_score": 1.0,
           "applied_count": 0, "violated_count": 0, "links": []}
    row.update(over)
    return row


def _summary_line(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        if line.startswith("[zmem] ingest-jsonl:"):
            return line.strip()
    return ""


def _json_out(stdout: str):
    """Parse the JSON document a command printed on stdout (the whole
    stdout is parsed from its first '{' or '[' -- the LAST LINE is not the
    document on the multi-line surfaces)."""
    text = (stdout or "").strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0] or [-1])
    if start < 0:
        raise ValueError("no JSON document in %r" % (stdout,))
    return json.loads(text[start:])


class _ConvergenceEdgeCase(unittest.TestCase):
    """AC21 -- the convergence edges of an authoritative import."""

    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-convergence-edges-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def _run(self, tmp, *args):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, env=_child_env(tmp), timeout=300)

    def _init(self, tmp):
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _q(self, tmp, sql, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _live_row(self, tmp, row_id=ROW_ID):
        row = self._q(tmp, "SELECT %s FROM memory WHERE id=?"
                      % ", ".join(_ROW_COLUMNS), (row_id,))
        return dict(zip(_ROW_COLUMNS, row[0])) if row else None

    def _write(self, tmp, name, rows) -> str:
        p = tmp / name
        with open(p, "w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(p)

    def _seed(self, tmp, rows):
        self._init(tmp)
        path = self._write(tmp, "seed.jsonl", rows)
        r = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return path

    def _export(self, tmp, name="v.jsonl") -> str:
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

    def _two_stores(self, tag):
        a = self.dir / (tag + "-a")
        b = self.dir / (tag + "-b")
        a.mkdir(parents=True, exist_ok=True)
        b.mkdir(parents=True, exist_ok=True)
        return a, b

    # -- (a) the state revision decides ---------------------------------
    def test_mixed_vector_follows_the_revision_not_the_counters(self):
        """The counter vector no longer decides anything: the STATE
        REVISION does.  (a1) a divergent counter vector at the SAME state
        revision merges NOTHING (an identical replay); (a2) the same
        divergent vector at a LATER state revision is accepted -- the later
        state wins (the local row takes the incoming trust and counters,
        even though the trust goes DOWN)."""
        for strict in (False, True):
            lane = "strict" if strict else "default"
            # (a1) the SAME state revision on both sides.
            a, b = self._two_stores("mixed-equal-" + lane)
            # B: applied 0, violated 2 (trust 0.9).
            self._seed(b, [_row(trust_score=0.9, applied_count=0,
                                violated_count=2)])
            # A: applied 2, violated 0 (trust 0.6) -- the same revision.
            self._seed(a, [_row(trust_score=0.6, applied_count=2,
                                violated_count=0)])
            export = self._export(a)
            before = self._live_row(b)
            self.assertIsNotNone(before, "AC21 (a1): the fixture must start "
                                        "with the row present in B")
            self._ingest(b, export, strict=strict)
            after = self._live_row(b)
            self.assertEqual(
                after, before,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (a1, %s lane): a divergent counter vector at the SAME "
                "state revision is an identical replay -- nothing merges, so "
                "B's row must stay byte-unchanged; B changed from %r to %r"
                % (lane, before, after))
            # (a2) A's row carries the LATER state revision (one public
            # write after the seed).
            a, b = self._two_stores("mixed-later-" + lane)
            self._seed(b, [_row(trust_score=0.9, applied_count=0,
                                violated_count=2)])
            self._seed(a, [_row(trust_score=0.6, applied_count=2,
                                violated_count=0)])
            self._feedback_applied(a)
            export = self._export(a)
            before = self._live_row(b)
            self._ingest(b, export, strict=strict)
            after = self._live_row(b)
            self.assertEqual(
                after["trust_score"], 0.6,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (a2, %s lane): the LATER state revision wins even when "
                "the trust goes DOWN -- the local row takes the incoming "
                "trust score; B holds %r" % (lane, after))
            self.assertEqual(
                after["applied_count"], 3,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (a2, %s lane): the later state wins on the counters "
                "too -- the local row takes the incoming applied_count; B "
                "holds %r" % (lane, after))
            self.assertEqual(
                after["violated_count"], 0,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (a2, %s lane): the later state wins on the counters "
                "too -- the local row takes the incoming violated_count; B "
                "holds %r" % (lane, after))
            self.assertEqual(
                after["content"], CONTENT,
                "AC21 (a2, %s lane): the row's content must not change; B "
                "holds %r" % (lane, after))

    def _feedback_applied(self, store):
        """One PUBLIC ``feedback --applied`` write: it moves the row's
        state revision forward (and its applied counter)."""
        r = self._run(store, "feedback", "--id", ROW_ID, "--applied")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    # -- (b) namespace-only conflict -------------------------------------
    def test_namespace_only_conflict_is_never_merged(self):
        """Same id, same content and type, a DIFFERENT namespace: the local
        row must stay byte-unchanged."""
        for strict in (False, True):
            lane = "strict" if strict else "default"
            a, b = self._two_stores("ns-conflict-" + lane)
            self._seed(b, [_row()])
            self._seed(a, [_row(namespace=NS_OTHER, applied_count=9,
                                trust_score=0.2)])
            # A's row carries the LATER state revision (one public write
            # after the seed), so only the IDENTITY check can keep the
            # merge from happening.
            self._feedback_applied(a)
            export = self._export(a)
            before = self._live_row(b)
            self._ingest(b, export, strict=strict)
            after = self._live_row(b)
            self.assertEqual(
                after, before,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (b, %s lane): a same-id row whose NAMESPACE differs is "
                "a conflicting identity and must never be merged -- even "
                "with the LATER state revision; B changed from %r to %r"
                % (lane, before, after))
            self.assertEqual(
                len(self._q(b, "SELECT id FROM memory")), 1,
                "AC21 (b, %s lane): the conflicting import must not add a "
                "second row; B holds %r" % (lane, self._q(b, "SELECT id FROM memory")))

    # -- (c) type-only conflict ------------------------------------------
    def test_type_only_conflict_is_never_merged(self):
        """Same id, same content, a DIFFERENT type: the local row must stay
        byte-unchanged."""
        for strict in (False, True):
            lane = "strict" if strict else "default"
            a, b = self._two_stores("type-conflict-" + lane)
            self._seed(b, [_row()])
            self._seed(a, [_row(type="fact", applied_count=9, trust_score=0.2)])
            # A's row carries the LATER state revision (one public write
            # after the seed), so only the IDENTITY check can keep the
            # merge from happening.
            self._feedback_applied(a)
            export = self._export(a)
            before = self._live_row(b)
            self._ingest(b, export, strict=strict)
            after = self._live_row(b)
            self.assertEqual(
                after, before,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (c, %s lane): a same-id row whose TYPE differs is a "
                "conflicting identity and must never be merged -- even with "
                "the LATER state revision; B changed from %r to %r"
                % (lane, before, after))
            self.assertEqual(
                len(self._q(b, "SELECT id FROM memory")), 1,
                "AC21 (c, %s lane): the conflicting import must not add a "
                "second row; B holds %r" % (lane, self._q(b, "SELECT id FROM memory")))

    # -- (d) strict identical replay -------------------------------------
    def test_strict_identical_replay_changes_nothing(self):
        """The same authoritative file imported twice with --strict: the two
        runs report the SAME summary line and the store's live rows do not
        move."""
        a, b = self._two_stores("strict-replay")
        self._seed(a, [_row()])
        self._init(b)
        export = self._export(a)
        first = self._ingest(b, export, strict=True)
        rows_after_first = self._q(
            b, "SELECT id, trust_score, applied_count, violated_count, tags "
               "FROM memory ORDER BY id")
        second = self._ingest(b, export, strict=True)
        rows_after_second = self._q(
            b, "SELECT id, trust_score, applied_count, violated_count, tags "
               "FROM memory ORDER BY id")
        self.assertTrue(
            _summary_line(first.stdout),
            "AC21 (d): the first strict import must print its summary line")
        self.assertEqual(
            _summary_line(second.stdout), _summary_line(first.stdout),
            "AC21 (d): an identical strict replay must report the SAME "
            "summary line as the first run; run 1 said %r and run 2 said %r"
            % (_summary_line(first.stdout), _summary_line(second.stdout)))
        self.assertEqual(
            rows_after_second, rows_after_first,
            "AC21 (d): an identical strict replay must leave the store's live "
            "rows unchanged; the rows changed from %r to %r"
            % (rows_after_first, rows_after_second))
        self.assertEqual(
            len(rows_after_second), 1,
            "AC21 (d): the replay must not duplicate the row; the store holds "
            "%r" % (rows_after_second,))

    # -- (e) the tag set + entity rebuild --------------------------------
    def test_tag_union_rebuilds_the_tag_derived_structures(self):
        """A later export with a NEW tag and the LATER state revision merges:
        the LATER state's tag set REPLACES the local one (the local-only tag
        must not survive) and the tag-derived entity links are rebuilt."""
        for strict in (False, True):
            lane = "strict" if strict else "default"
            a, b = self._two_stores("tags-" + lane)
            # B: the LOCAL tag set "alpha,gamma" -- "gamma" is local-only.
            self._seed(b, [_row(tags=TAGS_LOCAL_ONLY)])
            # A's LATER export: tags "alpha,beta" and the LATER state
            # revision (one public write after the seed).
            self._seed(a, [_row(tags=TAGS_NEW, applied_count=5)])
            self._feedback_applied(a)
            export = self._export(a)
            self._ingest(b, export, strict=strict)
            after = self._live_row(b)
            self.assertIsNotNone(
                after, "AC21 (e, %s lane): the fixture must keep the row in B"
                % lane)
            tags = {t.strip() for t in (after["tags"] or "").split(",") if t.strip()}
            self.assertIn(
                "alpha", tags,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (e, %s lane): the merged row must carry the LATER "
                "state's tag set (the later state's tag set replaces the "
                "local one); the row holds %r" % (lane, after["tags"]))
            self.assertIn(
                "beta", tags,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (e, %s lane): the later state's tag set replaces the "
                "local one -- the incoming tag must land on the local row; "
                "the row holds %r" % (lane, after["tags"]))
            self.assertNotIn(
                "gamma", tags,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (e, %s lane): the later state's tag set REPLACES the "
                "local one -- the LOCAL-ONLY tag must not survive the merge "
                "(a tag UNION would keep it); the row holds %r" % (lane,
                after["tags"]))
            # The rebuild is observable through the public reads: the row's
            # entity links carry the new tag, and the entity table exposes
            # the new tag as a linked entity.
            r = self._run(b, "get", "--id", ROW_ID)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            got = _json_out(r.stdout)
            names = {str(e.get("name")) for e in (got.get("entities") or [])}
            self.assertIn(
                "beta", names,
                "CORRECTED (owner decision 2026-11-29, state revision): "
                "AC21 (e, %s lane): the tag-derived structures must be "
                "REBUILT after the later state's tag set replaced the local "
                "one -- the row's entity links must carry the new tag; `get` "
                "reports the entities %r" % (lane, sorted(names)))
            r = self._run(b, "entity-list", "--json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            listed = _json_out(r.stdout)
            beta = [e for e in listed if str(e.get("name")) == "beta"]
            self.assertTrue(
                beta, "AC21 (e, %s lane): the entity table must expose the "
                      "new tag as an entity after the rebuild; `entity-list` "
                      "reports %r" % (lane, [e.get("name") for e in listed]))
            self.assertGreaterEqual(
                int(beta[0].get("links") or 0), 1,
                "AC21 (e, %s lane): the rebuilt entity must be LINKED to the "
                "merged row; `entity-list` reports %r" % (lane, beta[0]))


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


def test_replay_identity_and_vectors():
    """AC21 (#503) pytest entry point; the spec lives on the
    _ConvergenceEdgeCase legs (the state revision decides, namespace-only
    and type-only conflicts, strict identical replay, the tag set + entity
    rebuild).  Legs (a2), (b), (c) and (e) are RED at base; (a1) and (d)
    are GREEN guards."""
    _run_cases([
        (_ConvergenceEdgeCase,
         "test_mixed_vector_follows_the_revision_not_the_counters"),
        (_ConvergenceEdgeCase, "test_namespace_only_conflict_is_never_merged"),
        (_ConvergenceEdgeCase, "test_type_only_conflict_is_never_merged"),
        (_ConvergenceEdgeCase, "test_strict_identical_replay_changes_nothing"),
        (_ConvergenceEdgeCase,
         "test_tag_union_rebuilds_the_tag_derived_structures"),
    ])


if __name__ == "__main__":
    unittest.main()
