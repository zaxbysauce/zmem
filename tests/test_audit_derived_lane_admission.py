"""Issue #505 AC17 + AC19 acceptance checks: derived-lane admission and the
authoritative lanes' verbatim round-trip.

AC17 (``test_pages_training_and_store_integrity``) -- #505 AC4 for the lanes the frozen C4 did NOT drive.  The SAME trust/expiry/taint fixtures (an EXPIRED row, a TAINTED row, an ELIGIBLE row) traverse the DERIVED lanes:
(a) PAGES -- a page must not present an expired ordinary evidence-backed row as a source after ``page refresh``;
(b) TRAINING -- an expired or tainted row must not become a training capture source (the exported SFT view must not carry its id) while an eligible row still does;
(c) PROMOTE ``--id`` -- ``promote --id <expired|tainted id> --confirm`` must exit non-zero, write NOTHING and name the reason on stderr, while the eligible row still promotes;
(d) PROMOTE-STORE INTEGRITY -- the expired row is dropped together with its associations (no ``episode_memory`` row, no ``memory_link`` row, no episode ``summary_memory_id`` referencing it) and ``promote-store --dry-run`` projects the same exclusion.

AC19 (``test_authoritative_lanes_verbatim``) -- the AUTHORITATIVE lanes (``export-dataset`` and the offline ``backup`` snapshot) are round-trip / restore lanes: the expired and tainted rows must be PRESENT in both artifacts with their trust/taint values and their ``memory_expiry`` side record intact.  GUARD: green at base by design.

Every leg drives the REAL ``store.py`` CLI in child processes against throwaway stores; the module pins the store env BEFORE any storelib import and every child re-pins its own scratch store, so the operator's own store is never touched.

Run: python -X utf8 tests/test_audit_derived_lane_admission.py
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
NS = "project:audit505-derived"
EXPIRED_CONTENT = "DERIVED-EXPIRED-ROW rotation window closed for staging"
TAINTED_CONTENT = "DERIVED-TAINTED-ROW untrusted deploy lesson for staging"
ELIGIBLE_CONTENT = "DERIVED-ELIGIBLE-ROW stable deploy procedure: build then push"

# Module-top env pin (before ANY storelib import -- storelib freezes STORE_PATH at first import).
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-505-derived-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402  (shared pin/restore helper)

_PINNED_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR", "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON")
_ENV_TOKEN = _store_env_pin.acquire(_PINNED_KEYS)


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"), "ZMEM_DATA": str(_SCRATCH), "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"), "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"), "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8"})
for _k in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_k, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard; the wiring census requires it in every test file that names storelib/store.py -- after the env pin)

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST", "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID", "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT", "ZMEM_TRANSCRIPT", "ZMEM_TIER0",
    "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_CROSS_PROJECT", "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER", "ZMEM_BACKUP_DIR",
    "ZMEM_PROMOTION_REVIEW_DIR",
)


def _child_env(tmp: Path, embed_profile: str = "") -> dict:
    """A clean child environment pinned at THIS leg's throwaway store."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(tmp / "store.sqlite"), "ZMEM_DATA": str(tmp), "ZMEM_BACKUP_DIR": str(tmp / "backups"), "ZMEM_MODELS_DIR": str(tmp / "no-models"), "ZMEM_MODEL_AUTODOWNLOAD": "0", "ZMEM_PROMOTION_REVIEW_DIR": str(tmp / "promotion-review"), "ZMEM_SKILLS_DIRS": str(tmp / "skills"), "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    if embed_profile:
        env["ZMEM_EMBED_PROFILE"] = embed_profile
    return env


class _StoreCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit505-derived-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _run(self, tmp, *args, stdin=None, embed_profile=""):
        return subprocess.run([PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT), capture_output=True, text=True, input=stdin, env=_child_env(tmp, embed_profile=embed_profile), timeout=300)

    def _init(self, tmp):
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _q(self, path, sql, params=()):
        conn = sqlite3.connect(str(path))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _store_path(self, tmp):
        return tmp / "store.sqlite"

    def _add(self, tmp, type_, content, confidence=0.9, taint=None, expired=False, evidence=None):
        argv = ["add", "--namespace", NS, "--type", type_, "--content", content, "--signal", "test", "--confidence", str(confidence), "--json"]
        if taint:
            argv += ["--taint", taint]
        if expired:
            argv += ["--expiry-class", "setting", "--inject-until", "2020-01-01T00:00:00Z"]
        if evidence:
            argv += ["--evidence", evidence]
        r = self._run(tmp, *argv)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[-1])["id"]

    def _feedback(self, tmp, mid, times):
        for _ in range(times):
            r = self._run(tmp, "feedback", "--id", mid, "--applied")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _evidence(self, tmp, tag, kind="edit", session=None):
        payload = {"session_id": session or ("audit505-session-" + tag), "lane": "claude", "moment": "user_prompt", "kind": kind, "ts": "2026-11-01T08:00:00Z", "excerpt": "audit505 evidence %s" % tag, "ref_path": "audit505://%s" % tag, "ref_offset": 0}
        r = self._run(tmp, "evidence", "write", stdin=json.dumps(payload))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout.strip().splitlines()[-1].strip()

    def _listing(self, root):
        if not root.exists():
            return []
        return sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file())


class _DerivedLaneCase(_StoreCase):
    """AC17 -- the derived lanes apply eligibility BEFORE selection."""

    def test_pages_drop_expired_sources(self):
        tmp = self.dir / "pages"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        expired = self._add(tmp, "state", EXPIRED_CONTENT, confidence=0.95, expired=True, evidence=self._evidence(tmp, "expired"))
        eligible = self._add(tmp, "lesson", ELIGIBLE_CONTENT, confidence=0.62, evidence=self._evidence(tmp, "eligible"))
        r = self._run(tmp, "page", "refresh", "--id", "audit505-page", "--query", "deploy", "--namespace", NS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        sources = list(json.loads(r.stdout.strip().splitlines()[-1]).get("source_ids") or [])
        self.assertIn(eligible, sources, "AC17 (a): the ELIGIBLE row must still be a page source; the refresh reported %r" % (sources,))
        self.assertNotIn(expired, sources, "AC17 (a): a page must not present an EXPIRED row as a source after `page refresh`; the refresh reported %r" % (sources,))
        read = self._run(tmp, "page", "read", "--id", "audit505-page")
        self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
        page = json.loads(read.stdout.strip().splitlines()[-1])
        self.assertNotIn(expired, list(page.get("source_ids") or []), "AC17 (a): the published page must not carry the expired row as a source; it reports %r" % (page.get("source_ids"),))
        self.assertNotIn(EXPIRED_CONTENT, str(page.get("content") or ""), "AC17 (a): the published page must not render the expired row's content")
        self.assertIn(eligible, list(page.get("source_ids") or []), "AC17 (a): the published page must still carry the eligible row; it reports %r" % (page.get("source_ids"),))

    def _training_capture(self, tmp, memory_id, evidence_id, tag, session):
        """Deliver + acknowledge + complete ONE training capture."""
        payload = {
            "schema_version": 1, "delivery_snapshot_id": "00000000-0000-4000-8000-%012d" % tag, "task_id": "audit505-training-%d" % tag,
            "source_event_id": evidence_id, "project_key": "zmem", "session_id": session,
            "context_fence": "<zmem>\n- %s\n</zmem>\n" % memory_id, "ops_tokens": ["pytest"],
            "prompt": "Verify the training export contract.", "assistant_response": "The contract is verified.",
            "outcome_kind": "test", "outcome_value": "passed", "evidence_ref": evidence_id,
            "consent_scope": "explicit-training-opt-in", "content_license": "internal-review",
            "redaction_status": "redacted", "redaction_policy_version": "capture-v1",
            "captured_at": "2026-11-01T08:00:00Z", "memory_ids": [memory_id],
        }
        dp = tmp / ("delivery-%d.json" % tag)
        dp.write_text(json.dumps(payload), encoding="utf-8")
        r = self._run(tmp, "capture-training-delivery", "--input", str(dp), embed_profile="fake")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        ack = {"delivery_snapshot_id": payload["delivery_snapshot_id"], "session_id": payload["session_id"], "attestation": "audit505-host-display-attestation"}
        ap = tmp / ("ack-%d.json" % tag)
        ap.write_text(json.dumps(ack), encoding="utf-8")
        r = self._run(tmp, "capture-training-acknowledge", "--input", str(ap), embed_profile="fake")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        comp = {k: v for k, v in payload.items() if k not in ("context_fence", "ops_tokens", "captured_at")}
        cp = tmp / ("completion-%d.json" % tag)
        cp.write_text(json.dumps(comp), encoding="utf-8")
        r = self._run(tmp, "capture-training-completion", "--input", str(cp), embed_profile="fake")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_training_drops_expired_and_tainted_sources(self):
        tmp = self.dir / "training"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        expired = self._add(tmp, "state", EXPIRED_CONTENT, confidence=0.95, expired=True)
        tainted = self._add(tmp, "lesson", TAINTED_CONTENT, confidence=0.88, taint="untrusted_web")
        eligible = self._add(tmp, "lesson", ELIGIBLE_CONTENT, confidence=0.86)
        self._feedback(tmp, eligible, 3)
        for index, (tag, mid) in enumerate((("expired", expired), ("tainted", tainted), ("eligible", eligible)), start=1):
            session = "audit505-session-%d" % index
            ev = self._evidence(tmp, tag, kind="test_result", session=session)
            ep = self._run(tmp, "episode-open", "--namespace", NS, "--json")
            self.assertEqual(ep.returncode, 0, ep.stdout + ep.stderr)
            episode_id = json.loads(ep.stdout.strip().splitlines()[-1])["id"]
            add = self._run(tmp, "episode-add", "--episode", episode_id, "--memory", mid, "--json")
            self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
            self._training_capture(tmp, mid, ev, index, session)
        out = tmp / "training-out"
        r = self._run(tmp, "export-training", str(out), "--snapshot-id", "audit505-training-snapshot", "--reviewer-confirmed", embed_profile="fake")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        import pyarrow.parquet as parquet  # the exporter writes parquet too
        exported = []
        for row in parquet.read_table(out / "sft-000.parquet").to_pylist():
            ids = row.get("source_memory_ids") or []
            exported.extend(ids if isinstance(ids, list) else [ids])
        self.assertIn(eligible, exported, "AC17 (b): the ELIGIBLE row must still be a training capture source; the exported SFT view carries %r" % (exported,))
        self.assertNotIn(expired, exported, "AC17 (b): an EXPIRED row must not become a training capture source; the exported SFT view carries %r" % (exported,))
        self.assertNotIn(tainted, exported, "AC17 (b): a TAINTED row must not become a training capture source; the exported SFT view carries %r" % (exported,))

    def test_promote_by_id_refuses_ineligible_rows(self):
        tmp = self.dir / "promote"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        expired = self._add(tmp, "state", EXPIRED_CONTENT, confidence=0.95, expired=True)
        tainted = self._add(tmp, "lesson", TAINTED_CONTENT, confidence=0.88, taint="untrusted_web")
        eligible = self._add(tmp, "lesson", ELIGIBLE_CONTENT, confidence=0.9)
        self._feedback(tmp, eligible, 3)
        review, skills = tmp / "promotion-review", tmp / "skills"
        for mid, label in ((expired, "expired"), (tainted, "tainted")):
            before = (self._listing(review), self._listing(skills))
            r = self._run(tmp, "promote", "--id", mid, "--confirm")
            self.assertNotEqual(r.returncode, 0, "AC17 (c): `promote --id` for the %s row must be REFUSED (non-zero exit); rc=%r stdout=%r stderr=%r" % (label, r.returncode, r.stdout[-300:], r.stderr[-300:]))
            self.assertEqual((self._listing(review), self._listing(skills)), before, "AC17 (c): a refused `promote --id` for the %s row must write NOTHING into the promotion review dir or the skill dirs" % label)
            err = ((r.stderr or "") + (r.stdout or "")).lower()
            self.assertTrue(any(w in err for w in ("expir", "taint", "eligib", "refus")), "AC17 (c): the refusal for the %s row must name the reason on stderr; the output was %r" % (label, err[-300:]))
        before = self._listing(review)
        r = self._run(tmp, "promote", "--id", eligible, "--confirm")
        self.assertEqual(r.returncode, 0, "AC17 (c): `promote --id` for the ELIGIBLE row must still succeed; rc=%r stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        self.assertNotEqual(self._listing(review), before, "AC17 (c): the eligible row's promotion must still write its review candidate")

    def _promote_store_source(self, tmp):
        """A source store whose expired row is an episode member, the episode's summary, and a link endpoint."""
        self._init(tmp)
        expired = self._add(tmp, "state", EXPIRED_CONTENT, confidence=0.95, expired=True)
        eligible = self._add(tmp, "lesson", ELIGIBLE_CONTENT, confidence=0.86)
        ep = self._run(tmp, "episode-open", "--namespace", NS, "--json")
        self.assertEqual(ep.returncode, 0, ep.stdout + ep.stderr)
        episode_id = json.loads(ep.stdout.strip().splitlines()[-1])["id"]
        add = self._run(tmp, "episode-add", "--episode", episode_id, "--memory", expired, "--json")
        self.assertEqual(add.returncode, 0, add.stdout + add.stderr)
        link = self._run(tmp, "links", "--add", "--id", expired, "--id", eligible, "--relation", "related")
        self.assertEqual(link.returncode, 0, link.stdout + link.stderr)
        # The episode's summary pointer is set directly: no CLI writes an arbitrary summary_memory_id, and the fixture needs the expired row to BE the episode's summary.
        conn = sqlite3.connect(str(self._store_path(tmp)))
        try:
            conn.execute("UPDATE episode SET summary_memory_id=? WHERE id=?", (expired, episode_id))
            conn.commit()
        finally:
            conn.close()
        return expired, eligible

    def test_promote_store_drops_expired_row_and_associations(self):
        src, dst = self.dir / "ps-src", self.dir / "ps-dst"
        src.mkdir(parents=True, exist_ok=True)
        dst.mkdir(parents=True, exist_ok=True)
        expired, eligible = self._promote_store_source(src)
        self._init(dst)
        # The DRY RUN first, against the empty destination.
        dry = self._run(dst, "promote-store", "--from", str(self._store_path(src)), "--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        summary = dry.stdout.strip().splitlines()[-1]
        pairs = {k: int(v) for k, v in re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=(\d+)", summary)}
        would = None
        for key in ("would_promote", "would_copy"):
            if key in pairs:
                would = pairs[key]
                break
        if would is None:
            would = sum(v for k, v in pairs.items() if k.startswith("would_") and "skip" not in k and "dedup" not in k)
        self.assertEqual(would, 1, "AC17 (d): `promote-store --dry-run` must project the SAME exclusion the real promote applies -- only the ELIGIBLE row may be copied; the dry-run summary was %r" % summary)
        r = self._run(dst, "promote-store", "--from", str(self._store_path(src)))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        dstore = self._store_path(dst)
        self.assertEqual(self._q(dstore, "SELECT id FROM memory WHERE id=?", (expired,)), [], "AC17 (d): the EXPIRED row must not be carried into the destination")
        self.assertEqual(len(self._q(dstore, "SELECT id FROM memory WHERE id=?", (eligible,))), 1, "AC17 (d): the ELIGIBLE row must still be carried into the destination")
        self.assertEqual(self._q(dstore, "SELECT episode_id FROM episode_memory WHERE memory_id=?", (expired,)), [], "AC17 (d): no episode_memory row may reference the dropped id")
        self.assertEqual(self._q(dstore, "SELECT src_id FROM memory_link WHERE src_id=? OR dst_id=?", (expired, expired)), [], "AC17 (d): no memory_link row may reference the dropped id")
        self.assertEqual(self._q(dstore, "SELECT id FROM episode WHERE summary_memory_id=?", (expired,)), [], "AC17 (d): no episode summary_memory_id may reference the dropped id")


class _AuthoritativeLaneCase(_StoreCase):
    """AC19 -- the authoritative lanes stay verbatim (GUARD)."""

    def test_authoritative_lanes_verbatim(self):
        tmp = self.dir / "authoritative"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        expired = self._add(tmp, "state", EXPIRED_CONTENT, confidence=0.95, expired=True)
        tainted = self._add(tmp, "lesson", TAINTED_CONTENT, confidence=0.88, taint="untrusted_web")
        eligible = self._add(tmp, "lesson", ELIGIBLE_CONTENT, confidence=0.86)
        store = self._store_path(tmp)
        stored = {mid: self._q(store, "SELECT taint, trust_score FROM memory WHERE id=?", (mid,))[0] for mid in (expired, tainted, eligible)}
        expiry = self._q(store, "SELECT memory_id, inject_until, expiry_class FROM memory_expiry WHERE memory_id=?", (expired,))
        self.assertEqual(len(expiry), 1, "AC19: the fixture's expired row must carry its memory_expiry side record; the store holds %r" % (expiry,))
        ids = ((expired, "expired"), (tainted, "tainted"), (eligible, "eligible"))
        import pyarrow.parquet as parquet

        # (1) export-dataset -- a governed dataset directory.
        ds = tmp / "dataset"
        r = self._run(tmp, "export-dataset", str(ds), "--namespace", NS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = {row["id"]: row for row in parquet.read_table(ds / "data" / "memories-000.parquet").to_pylist()}
        for mid, label in ids:
            self.assertIn(mid, rows, "AC19 (export-dataset): the %s row must be PRESENT in the authoritative dataset export; it exported %r" % (label, sorted(rows)))
            self.assertEqual(rows[mid]["taint"], stored[mid][0], "AC19 (export-dataset): the %s row's taint must be carried verbatim (dataset %r, store %r)" % (label, rows[mid]["taint"], stored[mid][0]))
            self.assertAlmostEqual(float(rows[mid]["trust_score"]), float(stored[mid][1]), places=6, msg="AC19 (export-dataset): the %s row's trust_score must be carried verbatim (dataset %r, store %r)" % (label, rows[mid]["trust_score"], stored[mid][1]))
        expiry_rows = parquet.read_table(ds / "data" / "memory_expiry-000.parquet").to_pylist()
        self.assertEqual(len(expiry_rows), 1, "AC19 (export-dataset): the memory_expiry side record must be carried; the dataset holds %r" % (expiry_rows,))
        self.assertEqual((expiry_rows[0]["memory_id"], expiry_rows[0]["inject_until"], expiry_rows[0]["expiry_class"]), (expired, expiry[0][1], expiry[0][2]), "AC19 (export-dataset): the memory_expiry side record must be carried verbatim; the dataset holds %r and the store holds %r" % (expiry_rows, expiry))

        # (2) the offline backup snapshot.
        r = self._run(tmp, "backup")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        snaps = sorted((tmp / "backups").glob("store-*.sqlite"))
        self.assertTrue(snaps, "AC19 (backup): the default backup location must hold a snapshot; the backup output was %r" % r.stdout)
        snap = snaps[-1]
        for mid, label in ids:
            row = self._q(snap, "SELECT taint, trust_score FROM memory WHERE id=?", (mid,))
            self.assertEqual(len(row), 1, "AC19 (backup): the %s row must be PRESENT in the offline backup snapshot" % label)
            self.assertEqual(row[0][0], stored[mid][0], "AC19 (backup): the %s row's taint must survive the backup verbatim" % label)
            self.assertAlmostEqual(float(row[0][1]), float(stored[mid][1]), places=6, msg="AC19 (backup): the %s row's trust_score must survive the backup verbatim" % label)
        snap_expiry = self._q(snap, "SELECT memory_id, inject_until, expiry_class FROM memory_expiry WHERE memory_id=?", (expired,))
        self.assertEqual(len(snap_expiry), 1, "AC19 (backup): the memory_expiry side record must survive the backup; the snapshot holds %r" % (snap_expiry,))
        self.assertEqual(snap_expiry[0][1:], expiry[0][1:], "AC19 (backup): the memory_expiry side record must survive the backup verbatim")


# Published pytest entry points (flat node ids) + the direct-run entry.
def _run_cases(cases) -> None:
    """Run every (case_cls, method) pair and surface ALL failures together."""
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


def test_pages_training_and_store_integrity():
    """AC17 (#505) pytest entry point; the spec lives on the _DerivedLaneCase legs (pages, training, promote --id, promote-store integrity).  RED at base, GREEN after the fix."""
    _run_cases([
        (_DerivedLaneCase, "test_pages_drop_expired_sources"),
        (_DerivedLaneCase, "test_training_drops_expired_and_tainted_sources"),
        (_DerivedLaneCase, "test_promote_by_id_refuses_ineligible_rows"),
        (_DerivedLaneCase, "test_promote_store_drops_expired_row_and_associations"),
    ])


def test_authoritative_lanes_verbatim():
    """AC19 (#505) pytest entry point; the spec lives on the _AuthoritativeLaneCase leg (export-dataset + offline backup stay verbatim).  GUARD: green at base by design; its discrimination comes from the mutation probes."""
    _run_cases([(_AuthoritativeLaneCase, "test_authoritative_lanes_verbatim")])


if __name__ == "__main__":
    unittest.main()
