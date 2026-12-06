"""Issue #503 AC25 acceptance check: a PEER file may not assert an edge
about a row it did not author.

AC25 (``test_peer_authority_edge_withheld``) -- the verified gap of
``repro/peer-authority-edge-probe-894f7c80.out``: a peer file ingested with
``--trust untrusted-peer --allow-namespace NS`` carried a ``contradicts``
edge whose destination was a PRE-EXISTING LOCAL row the file never
authored, and the edge landed (base: ``links_added=1``).  A peer is never
authoritative over a row it did not author, so the edge must be REFUSED
and counted, and the STRICT lane must refuse the whole file.

Legs, through the REAL ``store.py`` CLI (every store is a throwaway
child-process store):

  (a) DEFAULT LANE -- the peer ROW lands, NO ``memory_link`` edge is
      inserted, and the summary reports the refused edge under
      ``authorship_refused=1``.
  (b) STRICT LANE -- the same file with ``--strict`` exits non-zero,
      NOTHING lands (no row, no edge) and stderr names the refusal.
  (c) THE SAME RULE FOR ``supports`` AND ``updates`` -- one leg each:
      the edge is refused, the row lands, ``authorship_refused`` counts.
  (d) ``related``, ``extends`` and ``derives`` ARE UNCHANGED -- a peer
      ``related`` edge into a local row still lands, clamped to 0.6.
  (e) A PEER-INTERNAL EDGE STILL LANDS -- a peer file with TWO rows and a
      ``contradicts`` edge between them lands the edge, clamped to 0.6.
  (f) THE AUTHORITATIVE IMPORT IS UNCHANGED -- the (a) file imported
      WITHOUT ``--trust untrusted-peer`` lands the edge.
  (g) THE LOCAL TOPIC IS NOT MARKED CONTESTED BY A PEER -- after the (a)
      import the belief refresh must not report the local topic as
      contested because of that edge.

(a), (b), (c) and (g) are RED at base; (d), (e) and (f) are GREEN guards
at base (they pin the behaviour that must NOT change).

Run: python -X utf8 tests/test_audit_peer_authority_edges.py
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
NS = "project:audit503-peer-authority"
PEER_ID = "d5000000-0000-4000-8000-000000000001"
PEER_ID_2 = "d5000000-0000-4000-8000-000000000002"
LOCAL_CONTENT = ("local convention: deploy only after the checklist passes")
PEER_CONTENT = "peer fact claiming the checklist is unnecessary"

# ---------------------------------------------------------------------------
# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
# ---------------------------------------------------------------------------
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-503-peer-authority-"))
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


def _summary_line(stdout: str) -> str:
    for line in (stdout or "").splitlines():
        if line.startswith("[zmem] ingest-jsonl:"):
            return line.strip()
    return ""


def _counter(summary: str, name: str):
    """One counter out of the ingest summary line (None when absent)."""
    m = re.search(r"\b%s=(\d+)" % re.escape(name), summary or "")
    return int(m.group(1)) if m else None


def _peer_row(row_id, links=None, content=PEER_CONTENT, tags="probe,peer"):
    """One peer memory row, optionally carrying edges."""
    return {"kind": "memory", "id": row_id, "namespace": NS, "type": "fact",
            "content": content, "signal": "test", "confidence": 0.9,
            "source_ref": "probe:peer-authority", "tags": tags,
            "ingestion_ts": "2026-11-29T00:00:00Z", "links": links or []}


class _PeerAuthorityCase(unittest.TestCase):
    """AC25 -- a peer file may not assert an edge about a local row."""

    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit503-peer-authority-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    # -- plumbing ---------------------------------------------------------
    def _store(self, tag):
        p = self.dir / tag
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _run(self, tmp, *args):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True, encoding="utf-8",
            env=_child_env(tmp), timeout=300)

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

    def _add_local(self, tmp):
        """A PRE-EXISTING LOCAL row the peer file did not author."""
        r = self._run(tmp, "add", "--namespace", NS, "--type", "convention",
                      "--content", LOCAL_CONTENT, "--signal", "test", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])["id"]

    def _ingest(self, tmp, path, peer=True, strict=False):
        args = ["ingest-jsonl", "--in", path]
        if peer:
            args += ["--trust", "untrusted-peer", "--allow-namespace", NS]
        if strict:
            args.append("--strict")
        return self._run(tmp, *args)

    def _edges(self, tmp):
        return self._q(tmp, "SELECT src_id, dst_id, relation, score "
                           "FROM memory_link ORDER BY src_id, dst_id")

    def _rows(self, tmp):
        return self._q(tmp, "SELECT id, type FROM memory ORDER BY id")

    # -- (a) the default lane refuses the edge ---------------------------
    def test_peer_authority_edge_withheld_default_lane(self):
        tmp = self._store("default-lane")
        self._run(tmp, "init")
        local = self._add_local(tmp)
        path = self._write(tmp, "peer.jsonl", [_peer_row(
            PEER_ID, links=[{"dst": local, "relation": "contradicts",
                             "score": 1.0}])])
        r = self._ingest(tmp, path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(
            PEER_ID, [row[0] for row in self._rows(tmp)],
            "AC25 (a): the peer ROW itself must still land (only the edge "
            "into the local row is refused); the store holds %r"
            % (self._rows(tmp),))
        self.assertEqual(
            self._edges(tmp), [],
            "AC25 (a): a peer edge that points at a LOCAL row the file did "
            "not author must be REFUSED; the store holds the edges %r"
            % (self._edges(tmp),))
        summary = _summary_line(r.stdout)
        self.assertEqual(
            _counter(summary, "authorship_refused"), 1,
            "AC25 (a): the refused edge must be counted as an authorship "
            "refusal; the summary says %r" % (summary,))
        self.assertEqual(
            _counter(summary, "links_added"), 0,
            "AC25 (a): no peer edge may be added for a local row; the "
            "summary says %r" % (summary,))
        trust = self._q(tmp, "SELECT trust_score FROM memory WHERE id=?",
                        (local,))
        self.assertEqual(
            trust[0][0], 1.0,
            "AC25 (a): the refused edge must not touch the local row's "
            "trust; the local row holds %r" % (trust[0][0],))

    # -- (b) the strict lane refuses the whole file ----------------------
    def test_peer_authority_edge_withheld_strict_lane(self):
        tmp = self._store("strict-lane")
        self._run(tmp, "init")
        local = self._add_local(tmp)
        path = self._write(tmp, "peer.jsonl", [_peer_row(
            PEER_ID, links=[{"dst": local, "relation": "contradicts",
                             "score": 1.0}])])
        r = self._ingest(tmp, path, strict=True)
        self.assertNotEqual(
            r.returncode, 0,
            "AC25 (b): the strict lane must exit non-zero on a peer file "
            "that asserts an edge about a row it did not author; the run "
            "exited 0 with %r" % (r.stdout,))
        self.assertNotIn(
            PEER_ID, [row[0] for row in self._rows(tmp)],
            "AC25 (b): the strict lane must land NOTHING; the store holds %r"
            % (self._rows(tmp),))
        self.assertEqual(
            self._edges(tmp), [],
            "AC25 (b): the strict lane must insert no edge; the store "
            "holds %r" % (self._edges(tmp),))
        stderr = (r.stderr or "")
        self.assertTrue(
            stderr.strip(),
            "AC25 (b): the strict lane must say WHY it refused; stderr is "
            "empty")
        self.assertRegex(
            stderr.lower(), r"refus|author",
            "AC25 (b): stderr must name the refusal (the refused edge / the "
            "authorship boundary); the child printed %r" % (r.stderr,))

    # -- (c) the same rule for supports and updates ----------------------
    def test_peer_authority_edge_withheld_supports_and_updates(self):
        for relation in ("supports", "updates"):
            tmp = self._store("lane-" + relation)
            self._run(tmp, "init")
            local = self._add_local(tmp)
            path = self._write(tmp, "peer.jsonl", [_peer_row(
                PEER_ID, links=[{"dst": local, "relation": relation,
                                 "score": 1.0}])])
            r = self._ingest(tmp, path)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn(
                PEER_ID, [row[0] for row in self._rows(tmp)],
                "AC25 (c, %s): the peer ROW itself must still land; the "
                "store holds %r" % (relation, self._rows(tmp),))
            self.assertEqual(
                self._edges(tmp), [],
                "AC25 (c, %s): a peer %s edge that points at a LOCAL row the "
                "file did not author must be REFUSED; the store holds the "
                "edges %r" % (relation, relation, self._edges(tmp),))
            summary = _summary_line(r.stdout)
            self.assertEqual(
                _counter(summary, "authorship_refused"), 1,
                "AC25 (c, %s): the refused edge must be counted as an "
                "authorship refusal; the summary says %r"
                % (relation, summary))

    # -- (d) related / extends / derives are unchanged --------------------
    def test_peer_authority_edge_unchanged_relations(self):
        for relation in ("related", "extends", "derives"):
            tmp = self._store("unchanged-" + relation)
            self._run(tmp, "init")
            local = self._add_local(tmp)
            path = self._write(tmp, "peer.jsonl", [_peer_row(
                PEER_ID, links=[{"dst": local, "relation": relation,
                                 "score": 1.0}])])
            r = self._ingest(tmp, path)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            edges = self._edges(tmp)
            self.assertEqual(
                len(edges), 1,
                "AC25 (d, %s): a peer %s edge into a local row still LANDS "
                "(only the authorship-bearing relations are withheld); the "
                "store holds the edges %r" % (relation, relation, edges))
            self.assertEqual(
                edges[0][2], relation,
                "AC25 (d, %s): the landed edge keeps its relation; the store "
                "holds %r" % (relation, edges))
            self.assertEqual(
                round(float(edges[0][3]), 6), 0.6,
                "AC25 (d, %s): a peer edge score stays clamped to the peer "
                "ceiling 0.6; the store holds %r" % (relation, edges))

    # -- (e) a peer-internal edge still lands ----------------------------
    def test_peer_authority_edge_peer_internal_edge_still_lands(self):
        tmp = self._store("peer-internal")
        self._run(tmp, "init")
        path = self._write(tmp, "peer.jsonl", [
            _peer_row(PEER_ID, links=[{"dst": PEER_ID_2,
                                       "relation": "contradicts",
                                       "score": 1.0}]),
            _peer_row(PEER_ID_2, content="peer row two about the checklist",
                      tags="probe,peer")])
        r = self._ingest(tmp, path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        edges = self._edges(tmp)
        self.assertEqual(
            len(edges), 1,
            "AC25 (e): an edge between two rows the peer file AUTHORED "
            "still lands; the store holds the edges %r" % (edges,))
        self.assertEqual(
            edges[0][0], PEER_ID,
            "AC25 (e): the peer-internal edge keeps its endpoints; the store "
            "holds %r" % (edges,))
        self.assertEqual(
            round(float(edges[0][3]), 6), 0.6,
            "AC25 (e): a peer edge score stays clamped to the peer ceiling "
            "0.6; the store holds %r" % (edges,))

    # -- (f) the authoritative import is unchanged ------------------------
    def test_peer_authority_edge_authoritative_import_unchanged(self):
        tmp = self._store("authoritative")
        self._run(tmp, "init")
        local = self._add_local(tmp)
        path = self._write(tmp, "peer.jsonl", [_peer_row(
            PEER_ID, links=[{"dst": local, "relation": "contradicts",
                             "score": 1.0}])])
        r = self._ingest(tmp, path, peer=False)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        edges = self._edges(tmp)
        self.assertEqual(
            len(edges), 1,
            "AC25 (f): an AUTHORITATIVE import lands the edge exactly as "
            "before; the store holds the edges %r" % (edges,))
        self.assertEqual(
            round(float(edges[0][3]), 6), 1.0,
            "AC25 (f): the authoritative import keeps the authored score; "
            "the store holds %r" % (edges,))

    # -- (g) the local topic is not marked contested by a peer ------------
    def test_peer_authority_edge_local_topic_not_contested(self):
        tmp = self._store("contested")
        self._run(tmp, "init")
        local = self._add_local(tmp)
        path = self._write(tmp, "peer.jsonl", [_peer_row(
            PEER_ID, links=[{"dst": local, "relation": "contradicts",
                             "score": 1.0}])])
        r = self._ingest(tmp, path)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # The belief refresh is the public surface that reports a contested
        # topic (storelib.beliefs._topic_contested).
        r = self._run(tmp, "consolidate", "--belief-heads", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        members = self._q(tmp, "SELECT head_id, source_id "
                               "FROM belief_head_source")
        local_heads = {head for head, source in members if source == local}
        self.assertTrue(
            local_heads,
            "AC25 (g): the belief refresh must have created a head over the "
            "local row; the head membership is %r" % (members,))
        states = [state for head, state in
                  self._q(tmp, "SELECT id, head_state FROM belief_head")
                  if head in local_heads]
        self.assertTrue(states, "AC25 (g): the local row's head must carry "
                                 "a state; the heads are %r" % (states,))
        self.assertNotIn(
            "contested", states,
            "AC25 (g): a peer edge about a local row must not mark the "
            "LOCAL topic contested; the local row's head holds %r"
            % (states,))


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


def test_peer_authority_edge_withheld():
    """AC25 (#503) pytest entry point; the spec lives on the
    _PeerAuthorityCase legs (the default lane, the strict lane, the
    supports/updates lanes, the unchanged relations, the peer-internal
    edge, the authoritative import and the contested topic).  Legs (a),
    (b), (c) and (g) are RED at base; (d), (e) and (f) are GREEN guards."""
    _run_cases([
        (_PeerAuthorityCase,
         "test_peer_authority_edge_withheld_default_lane"),
        (_PeerAuthorityCase, "test_peer_authority_edge_withheld_strict_lane"),
        (_PeerAuthorityCase,
         "test_peer_authority_edge_withheld_supports_and_updates"),
        (_PeerAuthorityCase,
         "test_peer_authority_edge_unchanged_relations"),
        (_PeerAuthorityCase,
         "test_peer_authority_edge_peer_internal_edge_still_lands"),
        (_PeerAuthorityCase,
         "test_peer_authority_edge_authoritative_import_unchanged"),
        (_PeerAuthorityCase,
         "test_peer_authority_edge_local_topic_not_contested"),
    ])


if __name__ == "__main__":
    unittest.main()
