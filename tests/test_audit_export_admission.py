"""Issue #505 acceptance checks: export eligibility before ranking/limits.

AC3 (``test_tight_pack``) -- one namespace holds three HIGHER-ranked but
ineligible rows (an EXPIRED row, a CREDENTIAL-shaped row, a TAINTED row) and
one lower-ranked eligible row, plus the same eligible content in
``user:global``.  Under a one-slot project budget the pack must return the
ELIGIBLE row, must not carry any ineligible row's content, must not repeat
the same bullet text across the project and the global section, and must not
disclose the operator's local store path.

AC4 (``test_lane_matrix``) -- the same trust/expiry/taint fixtures traverse
the DERIVED lanes (export-pack, promote, promote-store), which must apply
their eligibility policy BEFORE selection, and the AUTHORITATIVE lanes
(export-jsonl), which must carry trust/taint/expiry provenance verbatim.
Plus the peer-redaction leg: a peer file whose content carries a
credential-shaped string must be redacted under the DEFAULT capture mode.

Every leg drives the REAL ``store.py`` CLI in child processes against
throwaway stores; the module pins ``ZMEM_STORE`` / ``ZMEM_DATA`` /
``ZMEM_BACKUP_DIR`` BEFORE any storelib import and every child re-pins its
own scratch store, so the operator's own store is never touched.

RED at base, GREEN after the fix.

Run: python -X utf8 tests/test_audit_export_admission.py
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
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit505-pack"
GLOBAL_NS = "user:global"

# Fixture vocabulary.  Every content string is unique and stays under the
# 80 characters `promote --dry-run` prints, so a fixture can never be matched
# by accident.
EXPIRED_CONTENT = "PACK-EXPIRED-ROW rotation window closed for staging deploy"
CREDENTIAL_CONTENT = ("PACK-CREDENTIAL-ROW staging api_key="
                       "AKIAIOSFODNN7EXAMPLE rotate weekly")
CREDENTIAL_TOKEN = "AKIAIOSFODNN7EXAMPLE"
TAINTED_CONTENT = "PACK-TAINTED-ROW untrusted deploy lesson for staging"
ELIGIBLE_CONTENT = "PACK-ELIGIBLE-ROW stable deploy procedure: build then push"
# The peer leg's synthetic secret (the AWS documentation test vector).
PEER_SECRET = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
PEER_CONTENT = "peer shipped token AWS_SECRET_ACCESS_KEY=" + PEER_SECRET
PEER_NS = "project:audit505-peer"

# ---------------------------------------------------------------------------
# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
# ---------------------------------------------------------------------------
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-505-admission-"))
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
    shutil.rmtree(_SCRATCH, ignore_errors=True)


os.environ.update({
    "ZMEM_STORE": str(_SCRATCH / "store.sqlite"),
    "ZMEM_DATA": str(_SCRATCH),
    "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
    "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
    "ZMEM_MODEL_AUTODOWNLOAD": "0",
    "PYTHONIOENCODING": "utf-8",
})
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
    env.update({
        "ZMEM_STORE": str(tmp / "store.sqlite"),
        "ZMEM_DATA": str(tmp),
        "ZMEM_BACKUP_DIR": str(tmp / "backups"),
        "ZMEM_MODELS_DIR": str(tmp / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class _StoreCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit505-leg-"))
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

    def _add(self, tmp, namespace, type_, content, confidence, signal="test",
             taint=None, expiry_class=None, inject_until=None):
        argv = ["add", "--namespace", namespace, "--type", type_,
                "--content", content, "--confidence", str(confidence),
                "--signal", signal, "--json"]
        if taint:
            argv += ["--taint", taint]
        if expiry_class:
            argv += ["--expiry-class", expiry_class]
        if inject_until:
            argv += ["--inject-until", inject_until]
        r = self._run(tmp, *argv)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[0])["id"]

    def _feedback(self, tmp, mid, times):
        for _ in range(times):
            r = self._run(tmp, "feedback", "--id", mid, "--applied")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _insert_credential_row(self, tmp, namespace, content, confidence):
        """The CLI writer redacts at add time, so a credential-shaped row is
        planted the way the repo's own withhold test plants one: a direct
        sqlite INSERT (the sanctioned scrub-bypass simulation)."""
        mid = str(uuid.uuid4())
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            conn.execute(
                "INSERT INTO memory (id, namespace, type, content, tags,"
                " source_ref, confidence, signal, taint, ingestion_ts)"
                " VALUES (?, ?, 'lesson', ?, '', 'session:audit505', ?,"
                " 'test', 'trusted_internal', '2026-11-01T00:00:00Z')",
                (mid, namespace, content, confidence))
            conn.commit()
        finally:
            conn.close()
        return mid


def _project_section(pack_text: str) -> str:
    """The pack text up to the global section (the project section)."""
    marker = "## Cross-project lessons"
    return pack_text.split(marker)[0] if marker in pack_text else pack_text


class _TightPackCase(_StoreCase):
    """AC3 -- one-slot project budget over three ineligible rows."""

    def _fixture(self, tmp):
        self._init(tmp)
        expired = self._add(tmp, NS, "state", EXPIRED_CONTENT, 0.95,
                             expiry_class="setting",
                             inject_until="2020-01-01T00:00:00Z")
        credential = self._insert_credential_row(tmp, NS, CREDENTIAL_CONTENT,
                                                  0.90)
        tainted = self._add(tmp, NS, "lesson", TAINTED_CONTENT, 0.88,
                             taint="untrusted_web")
        eligible = self._add(tmp, NS, "lesson", ELIGIBLE_CONTENT, 0.62)
        global_row = self._add(tmp, GLOBAL_NS, "lesson", ELIGIBLE_CONTENT, 0.70)
        return {"expired": expired, "credential": credential,
                "tainted": tainted, "eligible": eligible, "global": global_row}

    def _pack(self, tmp, project_limit):
        r = self._run(tmp, "export-pack", "--namespace", NS,
                      "--project-limit", str(project_limit))
        self.assertEqual(r.returncode, 0,
                         "export-pack must exit 0 for a populated namespace; "
                         "stdout=%r stderr=%r" % (r.stdout[-300:],
                                                  r.stderr[-300:]))
        return r.stdout

    def test_tight_pack(self):
        tmp = self.dir / "pack"
        tmp.mkdir(parents=True, exist_ok=True)
        self._fixture(tmp)
        pack = self._pack(tmp, 1)

        # (1) the one-slot project budget must return the ELIGIBLE row.
        self.assertIn(
            ELIGIBLE_CONTENT, _project_section(pack),
            "AC3: with a one-slot project budget over three higher-ranked "
            "INELIGIBLE rows, the pack's project section must return the "
            "eligible row; the rendered project section was %r"
            % _project_section(pack))
        # (2) no ineligible row's content may reach the pack.
        for content, label in ((EXPIRED_CONTENT, "expired"),
                               (CREDENTIAL_CONTENT, "credential-shaped"),
                               (TAINTED_CONTENT, "tainted")):
            self.assertNotIn(
                content, pack,
                "AC3: the %s row's content must not reach the pack; the "
                "rendered pack was %r" % (label, pack))
        self.assertNotIn(
            CREDENTIAL_TOKEN, pack,
            "AC3: the credential-shaped row's secret must not reach the "
            "pack; the rendered pack was %r" % pack)
        # (3) the same bullet text must not be duplicated across the sections.
        self.assertEqual(
            pack.count(ELIGIBLE_CONTENT), 1,
            "AC3: the same bullet text must not be duplicated across the "
            "project and the global section; it rendered %d times in %r"
            % (pack.count(ELIGIBLE_CONTENT), pack))
        # (4) the pack must not disclose the operator's local store path.
        store_path = str(tmp / "store.sqlite")
        self.assertNotIn(
            store_path, pack,
            "AC3: the pack must not disclose the local store path %r; the "
            "rendered pack was %r" % (store_path, pack))
        self.assertNotIn(
            str(tmp), pack,
            "AC3: the pack must not disclose the local store directory %r; "
            "the rendered pack was %r" % (str(tmp), pack))

        # The wide pack carries the same rows: none of them may render.
        wide = self._pack(tmp, 10)
        for content, label in ((EXPIRED_CONTENT, "expired"),
                               (CREDENTIAL_CONTENT, "credential-shaped"),
                               (TAINTED_CONTENT, "tainted")):
            self.assertNotIn(
                content, wide,
                "AC3: the %s row's content must not reach the pack under any "
                "budget; the rendered pack was %r" % (label, wide))
        self.assertEqual(
            wide.count(ELIGIBLE_CONTENT), 1,
            "AC3: the same bullet text must not be duplicated across the "
            "project and the global section; it rendered %d times in %r"
            % (wide.count(ELIGIBLE_CONTENT), wide))


class _LaneMatrixCase(_StoreCase):
    """AC4 -- the same fixtures across the derived and authoritative lanes."""

    def _fixture(self, tmp):
        self._init(tmp)
        expired = self._add(tmp, NS, "state", EXPIRED_CONTENT, 0.95,
                             expiry_class="setting",
                             inject_until="2020-01-01T00:00:00Z")
        credential = self._insert_credential_row(tmp, NS, CREDENTIAL_CONTENT,
                                                  0.90)
        tainted = self._add(tmp, NS, "lesson", TAINTED_CONTENT, 0.88,
                             taint="untrusted_web")
        self._feedback(tmp, tainted, 4)
        eligible = self._add(tmp, NS, "lesson", ELIGIBLE_CONTENT, 0.86)
        self._feedback(tmp, eligible, 3)
        global_row = self._add(tmp, GLOBAL_NS, "lesson", ELIGIBLE_CONTENT, 0.84)
        return {"expired": expired, "credential": credential,
                "tainted": tainted, "eligible": eligible, "global": global_row}

    def test_derived_export_pack_applies_eligibility_before_selection(self):
        tmp = self.dir / "derived-pack"
        tmp.mkdir(parents=True, exist_ok=True)
        self._fixture(tmp)
        r = self._run(tmp, "export-pack", "--namespace", NS, "--project-limit",
                      "1")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(
            ELIGIBLE_CONTENT, _project_section(r.stdout),
            "AC4 (export-pack): the derived lane must apply eligibility "
            "BEFORE selection -- with a one-slot budget the eligible row "
            "must be the selected one; the project section was %r"
            % _project_section(r.stdout))
        for content, label in ((EXPIRED_CONTENT, "expired"),
                               (CREDENTIAL_CONTENT, "credential-shaped"),
                               (TAINTED_CONTENT, "tainted")):
            self.assertNotIn(
                content, r.stdout,
                "AC4 (export-pack): the %s row must not be selected by a "
                "derived lane; the rendered pack was %r" % (label, r.stdout))

    def test_derived_promote_applies_eligibility_before_selection(self):
        tmp = self.dir / "derived-promote"
        tmp.mkdir(parents=True, exist_ok=True)
        self._fixture(tmp)
        r = self._run(tmp, "promote", "--dry-run", "--namespace", NS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(
            ELIGIBLE_CONTENT, r.stdout,
            "AC4 (promote): the eligible lesson must still be a promotion "
            "candidate; the dry-run output was %r" % r.stdout)
        self.assertNotIn(
            TAINTED_CONTENT, r.stdout,
            "AC4 (promote): a TAINTED row must not be selected as a promotion "
            "candidate even when it outranks an eligible row; the dry-run "
            "output was %r" % r.stdout)

    def test_derived_promote_store_carries_no_expired_row(self):
        src = self.dir / "src"
        dst = self.dir / "dst"
        src.mkdir(parents=True, exist_ok=True)
        dst.mkdir(parents=True, exist_ok=True)
        ids = self._fixture(src)
        self._init(dst)
        r = self._run(dst, "promote-store", "--from", str(src / "store.sqlite"))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(
            self._q(dst, "SELECT id FROM memory WHERE id=?",
                    (ids["expired"],)), [],
            "AC4 (promote-store): an EXPIRED row must not be carried into the "
            "destination as a promotable row")
        self.assertEqual(
            len(self._q(dst, "SELECT id FROM memory WHERE id=?",
                        (ids["eligible"],))), 1,
            "AC4 (promote-store): the eligible row must still be carried into "
            "the destination (the lane must not stop merging altogether)")

    def test_authoritative_export_keeps_provenance_verbatim(self):
        tmp = self.dir / "authoritative"
        tmp.mkdir(parents=True, exist_ok=True)
        ids = self._fixture(tmp)
        out = str(tmp / "export.jsonl")
        r = self._run(tmp, "export-jsonl", "--out", out)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = [json.loads(line) for line in
                open(out, encoding="utf-8").read().splitlines() if line.strip()]
        mem = {row["id"]: row for row in rows if row.get("kind") == "memory"}
        self.assertIn(ids["tainted"], mem, "the tainted row must be exported")
        self.assertEqual(
            mem[ids["tainted"]]["taint"], "untrusted_web",
            "AC4 (export-jsonl): the authoritative lane must carry the row's "
            "taint verbatim")
        stored = self._q(tmp, "SELECT trust_score FROM memory WHERE id=?",
                         (ids["eligible"],))
        self.assertEqual(
            mem[ids["eligible"]]["trust_score"], stored[0][0],
            "AC4 (export-jsonl): the authoritative lane must carry the row's "
            "trust_score verbatim")
        expiry = [row for row in rows if row.get("kind") == "memory_expiry"]
        self.assertEqual(
            len(expiry), 1,
            "AC4 (export-jsonl): the authoritative lane must carry the "
            "memory_expiry side record verbatim")
        self.assertEqual(expiry[0]["memory_id"], ids["expired"])
        self.assertEqual(expiry[0]["inject_until"], "2020-01-01T00:00:00Z")

    def test_peer_ingest_redacts_credential_shaped_content(self):
        tmp = self.dir / "peer"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        mid = str(uuid.uuid4())
        row = {"kind": "memory", "id": mid, "namespace": PEER_NS,
               "type": "lesson", "content": PEER_CONTENT, "tags": "",
               "source_ref": "", "confidence": 0.9, "signal": "none"}
        path = tmp / "peer.jsonl"
        path.write_text(json.dumps(row) + "\n", encoding="utf-8")
        r = self._run(tmp, "ingest-jsonl", "--in", str(path), "--trust",
                      "untrusted-peer", "--allow-namespace", PEER_NS)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        landed = self._q(tmp, "SELECT content FROM memory WHERE id=?", (mid,))
        self.assertEqual(
            len(landed), 1,
            "AC4 (peer redaction): the peer row must land; rc=%r stdout=%r "
            "stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        stored = landed[0][0]
        self.assertNotIn(
            PEER_SECRET, stored,
            "AC4 (peer redaction): a peer file's credential-shaped content "
            "must be redacted under the DEFAULT capture mode; the stored "
            "content is %r" % stored)
        self.assertNotEqual(
            stored, PEER_CONTENT,
            "AC4 (peer redaction): a peer file's credential-shaped content "
            "must not be persisted verbatim; the stored content is %r"
            % stored)


# ---------------------------------------------------------------------------
# Published pytest entry points (flat node ids) + the direct-run entry.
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


def test_tight_pack():
    """AC3 (#505) pytest entry point; the spec lives on
    _TightPackCase.test_tight_pack.  RED at base, GREEN after the fix."""
    _run_cases([(_TightPackCase, "test_tight_pack")])


def test_lane_matrix():
    """AC4 (#505) pytest entry point; the spec lives on the
    _LaneMatrixCase legs (derived lanes, authoritative lanes, peer
    redaction).  RED at base, GREEN after the fix."""
    _run_cases([
        (_LaneMatrixCase,
         "test_derived_export_pack_applies_eligibility_before_selection"),
        (_LaneMatrixCase,
         "test_derived_promote_applies_eligibility_before_selection"),
        (_LaneMatrixCase, "test_derived_promote_store_carries_no_expired_row"),
        (_LaneMatrixCase,
         "test_authoritative_export_keeps_provenance_verbatim"),
        (_LaneMatrixCase, "test_peer_ingest_redacts_credential_shaped_content"),
    ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
