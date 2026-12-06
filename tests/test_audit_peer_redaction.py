"""Issue #505 AC18 acceptance check: the peer secret policy.

AC18 (``test_peer_secret_policy``) -- #505 AC4's peer-redaction half, driven
through the REAL ``store.py`` CLI.  A PEER file
(``ingest-jsonl --trust untrusted-peer --allow-namespace <ns>``) carries:

  * a REDACTABLE credential shape (a synthetic AWS key) -- the peer lane
    must land it REDACTED (the secret value absent from the stored content);
  * an UNREDACTABLE secret shape (the ``sudo -S`` refusal shape -- the
    password arrives on stdin, so there is no safe value span to redact) --
    the row must be absent from ``memory`` and NO plaintext copy of it may
    be persisted anywhere the CLI writes (not in the store file, not in its
    WAL sidecars, and not in the quarantine ledger);
  * a benign row -- it must still land.

Legs:
  (a) the DEFAULT capture mode;
  (b) an explicit ``--capture-mode manual`` on a PEER file -- the redactable
      row is STILL redacted (peer trust forces the secret policy);
  (c) ``--strict`` -- the file carrying the unredactable row is refused whole
      (non-zero exit, nothing lands, no quarantine record), while the file
      carrying only the redactable row lands redacted;
  (d) the CONTRAST leg -- an AUTHORITATIVE import of the same redactable row
      under the default capture mode keeps today's behaviour (stored verbatim
      with an advisory).  GUARD: green at base by design.

RED at base for (a), (b) and (c); GREEN at base for (d).

Run: python -X utf8 tests/test_audit_peer_redaction.py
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
NS = "project:audit505-peer-secret"

# The redactable credential shape: a synthetic AWS key (the documentation
# test vector).  The unredactable shape: the refusal-only `sudo -S` detector
# -- the password arrives on stdin, so no value span exists to redact.
REDACTABLE_SECRET = "AKIAIOSFODNN7EXAMPLE"
REDACTABLE_CONTENT = "peer staging api_key=" + REDACTABLE_SECRET + " rotate weekly"
UNREDACTABLE_CONTENT = "peer echo hunter2pipe | sudo -S /usr/bin/privileged-tool"
UNREDACTABLE_TOKEN = "hunter2pipe"
BENIGN_CONTENT = "peer benign deployment note"
REDACTABLE_ID = "a6000000-0000-4000-8000-000000000001"
UNREDACTABLE_ID = "a6000000-0000-4000-8000-000000000002"
BENIGN_ID = "a6000000-0000-4000-8000-000000000003"

# ---------------------------------------------------------------------------
# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
# ---------------------------------------------------------------------------
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-505-peer-secret-"))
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
    "ZMEM_PROMOTION_REVIEW_DIR", "ZMEM_CAPTURE_MODE",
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


def _peer_row(row_id: str, content: str) -> dict:
    return {"kind": "memory", "id": row_id, "namespace": NS, "type": "lesson",
            "content": content, "tags": "", "source_ref": "",
            "confidence": 0.9, "signal": "none",
            "ingestion_ts": "2026-11-01T00:00:00Z"}


class _PeerSecretCase(unittest.TestCase):
    """AC18 -- the peer secret policy."""

    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit505-peer-secret-"))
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

    def _write(self, tmp, name, rows):
        """Write the peer file under ``inputs/`` -- the scan below looks for
        persisted plaintext everywhere the CLI writes, so the operator's own
        input file must not be counted as a CLI write."""
        d = tmp / "inputs"
        d.mkdir(parents=True, exist_ok=True)
        path = d / name
        with open(path, "w", encoding="utf-8", newline="\n") as f:
            for row in rows:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        return str(path)

    def _content(self, tmp, row_id):
        row = self._q(tmp, "SELECT content FROM memory WHERE id=?", (row_id,))
        return row[0][0] if row else None

    def _scan_for(self, tmp, needle):
        """Every file under the leg's scratch tree that holds ``needle``."""
        hits = []
        for path in sorted(tmp.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(tmp)
            if rel.parts and rel.parts[0] == "inputs":
                continue
            try:
                blob = path.read_bytes()
            except OSError:
                continue
            if needle.encode("utf-8") in blob:
                hits.append(str(rel))
        return hits

    def _peer_ingest(self, tmp, path, extra=()):
        return self._run(tmp, "ingest-jsonl", "--in", path, "--trust",
                         "untrusted-peer", "--allow-namespace", NS, *extra)

    def test_default_capture_mode_redacts_and_refuses(self):
        tmp = self.dir / "default"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write(tmp, "peer.jsonl", [
            _peer_row(REDACTABLE_ID, REDACTABLE_CONTENT),
            _peer_row(UNREDACTABLE_ID, UNREDACTABLE_CONTENT),
            _peer_row(BENIGN_ID, BENIGN_CONTENT)])
        r = self._peer_ingest(tmp, path)
        self.assertEqual(r.returncode, 0,
                         "AC18 (a): the peer import must succeed; rc=%r "
                         "stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:],
                                                  r.stderr[-300:]))
        stored = self._content(tmp, REDACTABLE_ID)
        self.assertIsNotNone(
            stored, "AC18 (a): the REDACTABLE peer row must land; the store "
                    "holds %r" % (self._q(tmp, "SELECT id FROM memory"),))
        self.assertNotIn(
            REDACTABLE_SECRET, stored,
            "AC18 (a): the REDACTABLE peer row must land REDACTED; the "
            "stored content is %r" % (stored,))
        self.assertNotEqual(
            stored, REDACTABLE_CONTENT,
            "AC18 (a): the REDACTABLE peer row must not be stored verbatim")
        self.assertIsNone(
            self._content(tmp, UNREDACTABLE_ID),
            "AC18 (a): the UNREDACTABLE peer row must not land in `memory`")
        self.assertEqual(
            self._content(tmp, BENIGN_ID), BENIGN_CONTENT,
            "AC18 (a): the peer file's benign row must still land")
        hits = self._scan_for(tmp, UNREDACTABLE_TOKEN)
        self.assertEqual(
            hits, [],
            "AC18 (a): NO plaintext copy of the unredactable peer row may be "
            "persisted anywhere the CLI writes (the quarantine ledger "
            "included); the secret was found in %r" % (hits,))

    def test_explicit_manual_capture_mode_still_redacts(self):
        tmp = self.dir / "manual"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write(tmp, "peer.jsonl", [
            _peer_row(REDACTABLE_ID, REDACTABLE_CONTENT),
            _peer_row(BENIGN_ID, BENIGN_CONTENT)])
        r = self._peer_ingest(tmp, path, ("--capture-mode", "manual"))
        self.assertEqual(r.returncode, 0,
                         "AC18 (b): the peer import must succeed; rc=%r "
                         "stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:],
                                                  r.stderr[-300:]))
        stored = self._content(tmp, REDACTABLE_ID)
        self.assertIsNotNone(
            stored, "AC18 (b): the REDACTABLE peer row must land")
        self.assertNotIn(
            REDACTABLE_SECRET, stored,
            "AC18 (b): peer trust forces the secret policy -- an explicit "
            "`--capture-mode manual` must still land the row REDACTED; the "
            "stored content is %r" % (stored,))

    def test_strict_lane_refuses_the_unredactable_file(self):
        tmp = self.dir / "strict"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write(tmp, "peer.jsonl", [
            _peer_row(REDACTABLE_ID, REDACTABLE_CONTENT),
            _peer_row(UNREDACTABLE_ID, UNREDACTABLE_CONTENT),
            _peer_row(BENIGN_ID, BENIGN_CONTENT)])
        r = self._peer_ingest(tmp, path, ("--strict",))
        self.assertNotEqual(
            r.returncode, 0,
            "AC18 (c): the strict peer lane must REFUSE the file carrying the "
            "unredactable row as a whole; rc=%r stdout=%r stderr=%r"
            % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        self.assertEqual(
            self._q(tmp, "SELECT id FROM memory"), [],
            "AC18 (c): NOTHING from a refused peer file may land")
        hits = self._scan_for(tmp, UNREDACTABLE_TOKEN)
        self.assertEqual(
            hits, [],
            "AC18 (c): a refused peer file must leave no quarantine record "
            "holding the unredactable row; the secret was found in %r"
            % (hits,))
        # The file carrying only the redactable row lands REDACTED.
        tmp2 = self.dir / "strict-redactable"
        tmp2.mkdir(parents=True, exist_ok=True)
        self._init(tmp2)
        path2 = self._write(tmp2, "peer.jsonl", [
            _peer_row(REDACTABLE_ID, REDACTABLE_CONTENT)])
        r2 = self._peer_ingest(tmp2, path2, ("--strict",))
        self.assertEqual(r2.returncode, 0,
                         "AC18 (c): the strict peer lane must ACCEPT a file "
                         "whose only row is redactable; rc=%r stdout=%r "
                         "stderr=%r" % (r2.returncode, r2.stdout[-300:],
                                        r2.stderr[-300:]))
        stored = self._content(tmp2, REDACTABLE_ID)
        self.assertIsNotNone(
            stored, "AC18 (c): the REDACTABLE peer row must land")
        self.assertNotIn(
            REDACTABLE_SECRET, stored,
            "AC18 (c): the REDACTABLE peer row must land REDACTED in the "
            "strict lane too; the stored content is %r" % (stored,))

    def test_authoritative_import_keeps_todays_behaviour(self):
        tmp = self.dir / "authoritative"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        path = self._write(tmp, "authoritative.jsonl", [
            _peer_row(REDACTABLE_ID, REDACTABLE_CONTENT)])
        r = self._run(tmp, "ingest-jsonl", "--in", path)
        self.assertEqual(r.returncode, 0,
                         "AC18 (d): the authoritative import must succeed; "
                         "rc=%r stdout=%r stderr=%r" % (r.returncode,
                                                        r.stdout[-300:],
                                                        r.stderr[-300:]))
        stored = self._content(tmp, REDACTABLE_ID)
        self.assertEqual(
            stored, REDACTABLE_CONTENT,
            "AC18 (d): the AUTHORITATIVE lane keeps today's behaviour -- the "
            "row is stored verbatim; the stored content is %r" % (stored,))
        low = ((r.stderr or "") + (r.stdout or "")).lower()
        self.assertTrue(
            "capture policy: possible secret-like text matched pattern" in low,
            "AC18 (d): the authoritative import must still emit the advisory; "
            "the output was %r" % ((r.stderr or "")[-300:],))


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


def test_peer_secret_policy():
    """AC18 (#505) pytest entry point; the spec lives on the _PeerSecretCase
    legs (default capture mode, explicit manual, strict lane, authoritative
    contrast).  Legs (a), (b) and (c) are RED at base; (d) is a GREEN guard
    leg."""
    _run_cases([
        (_PeerSecretCase, "test_default_capture_mode_redacts_and_refuses"),
        (_PeerSecretCase,
         "test_explicit_manual_capture_mode_still_redacts"),
        (_PeerSecretCase, "test_strict_lane_refuses_the_unredactable_file"),
        (_PeerSecretCase, "test_authoritative_import_keeps_todays_behaviour"),
    ])


if __name__ == "__main__":
    unittest.main()
