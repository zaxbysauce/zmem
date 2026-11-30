"""Issue #517 AC20 acceptance check: the operator shell channel and the
default purge target.

AC20 (``test_shell_channel_and_purge_default``) -- #517 AC1 / AC2 beyond the
frozen C5 / C6.  The hygiene report's upgrade action must be executable in
the operator's shell, and ``purge --scrub-backups`` must resolve its default
backup directory.

Legs:
  (a) SPACED PATHS -- the report is produced by a store whose directory AND
      whose ``store.py`` path contain a space; the report must offer a
      command that runs in PowerShell AND a command that runs in cmd, and it
      must LABEL which shell each command is for;
  (b) HOSTILE NON-CONTENT ARGUMENT -- the hygiene proof_ref carries
      ``%PATH%`` and an embedded double quote; the offered commands must
      still deliver a byte-equal ``source_ref`` to the updated row;
  (c) LONG CONTENT -- the target row's content is 20 000 characters (the
      store's content cap is 65 536) with spaces, quotes and non-ASCII; the
      offered commands must deliver it byte-equal (a command line that
      embeds the content cannot);
  (p) POSIX CONTROL -- the offered command must also run under ``/bin/sh``
      and deliver the content byte-equal (non-Windows only);
  (e) PURGE DEFAULT -- ``purge --id <id> --scrub-backups`` with ``--out-dir``
      omitted scrubs ``$ZMEM_BACKUP_DIR`` when it is set and
      ``<store dir>/backups`` when it is not, and names the directory it
      scrubbed;
  (own-a/b/c) SIDECAR OWNERSHIP -- the hygiene sidecars are the TARGET's OWN
      files: an unrelated pre-existing file at either deterministic path and
      an orphan owner marker must be REFUSED (exit 2, nothing written, the
      pre-existing bytes untouched); (own-d) a target-owned pair is REPLACED.

SCOPE FACT (leg (d), NOT asserted here): ``update --content X --content -``
is accepted by argparse today (the last value wins) and the update LANDS a
row with EMPTY content -- base rc=0, a new live row is written.  The mutual
exclusion the contract wants cannot be expressed without knowing the new flag
name, so this file records the observation instead of freezing it.

Every leg drives the REAL ``store.py`` CLI in child processes against
throwaway stores; the module pins the store env BEFORE any storelib import.
Run: python -X utf8 tests/test_audit_operator_channel.py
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
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit517-operator"
GROUNDED_CONTENT = "audit517 grounded neighbour content"
HOSTILE_PROOF_REF = 'session:audit517 %PATH% "quoted"'
LONG_CONTENT = (("audit517 long content caf\u00e9 \u4e2d\u6587 \"quoted\" "
                 "it's a&b %PATH% ") * 400)[:20000]

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-517-operator-"))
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
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard; the wiring census requires it in every store-touching test file -- after the env pin)

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST", "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID", "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT", "ZMEM_TRANSCRIPT", "ZMEM_TIER0",
    "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_CROSS_PROJECT", "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER", "ZMEM_BACKUP_DIR",
    "ZMEM_PROMOTION_REVIEW_DIR", "ZMEM_CAPTURE_MODE",
)


def _child_env(store_path: Path, backup_dir: Path | None = None) -> dict:
    """A clean child environment pinned at THIS leg's throwaway store."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(store_path), "ZMEM_DATA": str(store_path.parent), "ZMEM_MODELS_DIR": str(store_path.parent / "no-models"), "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    if backup_dir is not None:
        env["ZMEM_BACKUP_DIR"] = str(backup_dir)
    return env


def _mem_row(**over) -> dict:
    row = {"kind": "memory", "id": str(uuid.uuid4()), "namespace": NS, "type": "lesson", "content": "audit517 row", "tags": "", "source_ref": "", "confidence": 0.7, "signal": "test", "valid_from": "", "valid_until": "", "update_of": "", "taint": "trusted_internal", "ingestion_ts": "2026-11-01T00:00:00Z", "superseded_at": "", "supersede_reason": "", "merged_from": "", "trust_score": 0.7, "applied_count": 0, "violated_count": 0, "links": []}
    row.update(over)
    return row


def _strings(value):
    """Every string value inside a nested structure."""
    if isinstance(value, str):
        yield value
    else:
        items = value.values() if isinstance(value, dict) else (value if isinstance(value, (list, tuple)) else ())
        for item in items:
            yield from _strings(item)


class _OperatorCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit517-operator-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self._seq = 0

    def _run(self, store_path, *args, backup_dir=None):
        return subprocess.run([PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT), capture_output=True, text=True, env=_child_env(store_path, backup_dir), timeout=300)
    def _run_with(self, store_path, store_py, *args):
        return subprocess.run([PY, "-X", "utf8", str(store_py), *args], cwd=str(REPO_ROOT), capture_output=True, text=True, env=_child_env(store_path), timeout=300)

    def _init(self, store_path):
        r = self._run(store_path, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _q(self, store_path, sql, params=()):
        conn = sqlite3.connect(str(store_path))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def _pristine(self, store_path, dest: Path):
        src = sqlite3.connect(str(store_path))
        out = sqlite3.connect(str(dest))
        try:
            src.backup(out)
        finally:
            out.close()
            src.close()

    def _restore(self, store_path, pristine: Path):
        shutil.copyfile(str(pristine), str(store_path))
        for side in ("-wal", "-shm"):
            p = Path(str(store_path) + side)
            if p.exists():
                p.unlink()

    def _oem_encoding(self) -> str:
        try:
            import ctypes
            return "cp%d" % ctypes.windll.kernel32.GetOEMCP()
        except Exception:  # pragma: no cover - non-Windows
            return "utf-8"

    def _paste(self, store_path, work: Path, command: str, shell: str, stdin_text: str):
        """Write the action as a pasted line into a shell script and run it.

        The paste script itself lives in a SPACE-FREE directory: ``cmd /s /c``
        strips the outer quotes of its command line, so a paste script under
        a spaced directory is split at the space -- a harness artefact."""
        self._seq += 1
        paste = self.dir / "paste"
        paste.mkdir(parents=True, exist_ok=True)
        if shell == "powershell":
            script = paste / ("paste-%d.ps1" % self._seq)
            script.write_text(command + "\n", encoding="utf-8-sig", newline="\r\n")
            argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
        else:
            script = paste / ("paste-%d.cmd" % self._seq)
            script.write_bytes((command + "\r\n").encode(self._oem_encoding(), errors="replace"))
            argv = ["cmd.exe", "/d", "/s", "/c", str(script)]
        return subprocess.run(argv, cwd=str(work), capture_output=True, text=True, env=_child_env(store_path), timeout=300, input=stdin_text)

    def _updated(self, store_path, none_id):
        return self._q(store_path, "SELECT id, content FROM memory WHERE superseded_at IS NULL AND update_of=?", (none_id,))
    def _prepare(self, store_path, none_content, proof_ref):
        """Build the hygiene fixture; return its paths WITHOUT running hygiene
        (the ownership legs squat on the sidecar paths first)."""
        self._init(store_path)
        none_id = str(uuid.uuid4())
        grounded_id = str(uuid.uuid4())
        none_row = _mem_row(id=none_id, content=none_content, signal="none", ingestion_ts="2026-11-01T00:00:00Z")
        none_row["links"] = [{"dst": grounded_id, "relation": "supports", "score": 0.6, "created_at": "2026-11-02T00:00:00Z"}]
        grounded_row = _mem_row(id=grounded_id, content=GROUNDED_CONTENT, signal="test", ingestion_ts="2026-11-05T00:00:00Z")
        seed = store_path.parent / "seed.jsonl"
        with open(seed, "w", encoding="utf-8", newline="\n") as f:
            for row in (none_row, grounded_row):
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        r = self._run(store_path, "ingest-jsonl", "--in", str(seed))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        snapshot = store_path.parent / "snapshot.sqlite"
        shutil.copyfile(str(store_path), str(snapshot))
        for sidecar in ("-wal", "-shm"):
            src = Path(str(store_path) + sidecar)
            if src.exists():
                shutil.copyfile(str(src), str(snapshot) + sidecar)
        origin = store_path.parent / "origin-map.json"
        origin.write_text(json.dumps({none_id: {"origin": "hermes"}}), encoding="utf-8")
        evidence = store_path.parent / "evidence-map.json"
        evidence.write_text(json.dumps([{"none_id": none_id, "grounded_id": grounded_id, "proof_ref": proof_ref, "justification": "grounded by a later reviewed lesson"}]), encoding="utf-8")
        return none_id, snapshot, origin, evidence, store_path.parent / "report.json"


class _ShellChannelCase(_OperatorCase):
    """AC20 (a)-(c) -- the hygiene action's shell channel."""

    def _fixture(self, store_path, store_py, none_content, proof_ref):
        """Build the fixture and run the real hygiene report."""
        none_id, snapshot, origin, evidence, report = self._prepare(store_path, none_content, proof_ref)
        r = self._run_with(store_path, store_py, "hygiene", "--store", str(snapshot), "--origin-map", str(origin), "--evidence-map", str(evidence), "--out", str(report), "--format", "json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(report.read_text(encoding="utf-8"))
        plan = data.get("none_upgrade_plan") or []
        self.assertEqual(len(plan), 1, "the fixture must produce exactly one hygiene action; the report was %r" % (data,))
        return none_id, plan[0]

    def _exercise(self, store_path, store_py, none_content, proof_ref):
        """Read the report, execute EVERY offered command in BOTH shells."""
        none_id, entry = self._fixture(store_path, store_py, none_content, proof_ref)
        commands = [s for s in _strings(entry) if " update " in s]
        self.assertTrue(commands, "AC20: the hygiene action must offer at least one runnable command; the entry was %r" % (entry,))
        pristine = store_path.parent / "pristine.sqlite"
        self._pristine(store_path, pristine)
        work = store_path.parent
        results = []
        for command in commands:
            for shell in ("powershell", "cmd"):
                self._restore(store_path, pristine)
                r = self._paste(store_path, work, command, shell, none_content)
                rows = self._updated(store_path, none_id)
                source_ref = None
                if rows:
                    ref = self._q(store_path, "SELECT source_ref FROM memory WHERE id=?", (rows[0][0],))
                    source_ref = ref[0][0] if ref else None
                results.append({"command": command, "shell": shell, "rc": r.returncode, "content": rows[0][1] if rows else None, "source_ref": source_ref, "stdout": r.stdout, "stderr": r.stderr})
        return none_id, entry, results

    def _assert_channel(self, results, expected_content, label):
        ps = [x for x in results if x["shell"] == "powershell" and x["rc"] == 0 and x["content"] == expected_content]
        cmd = [x for x in results if x["shell"] == "cmd" and x["rc"] == 0 and x["content"] == expected_content]
        self.assertTrue(ps, "%s: no offered command ran in PowerShell and delivered the intended content; the runs were %r" % (label, [(x["shell"], x["rc"], x["content"]) for x in results]))
        self.assertTrue(cmd, "%s: no offered command ran in cmd and delivered the intended content; the runs were %r" % (label, [(x["shell"], x["rc"], x["content"]) for x in results]))

    @unittest.skipUnless(os.name == "nt", "the shell channel legs are Windows shell legs")
    def test_spaced_paths_offer_both_shells(self):
        root = self.dir / "spaced dir"
        scripts = root / "scripts"
        shutil.copytree(SCRIPTS_DIR, scripts, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        store = root / "store" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        none_id, entry, results = self._exercise(store, scripts / "store.py", "audit517 spaced target content", "session:audit517")
        texts = list(_strings(entry))
        self.assertTrue(any(re.search(r"\b(powershell|pwsh)\b", t, re.I) for t in texts), "AC20 (a): the hygiene entry must LABEL the PowerShell command; the entry was %r" % (entry,))
        self.assertTrue(any(re.search(r"\bcmd\b", t, re.I) for t in texts), "AC20 (a): the hygiene entry must LABEL the cmd command; the entry was %r" % (entry,))
        self._assert_channel(results, "audit517 spaced target content", "AC20 (a)")

    @unittest.skipUnless(os.name == "nt", "the shell channel legs are Windows shell legs")
    def test_hostile_proof_ref_survives_both_shells(self):
        store = self.dir / "hostile" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        none_id, entry, results = self._exercise(store, STORE_PY, "audit517 hostile target content", HOSTILE_PROOF_REF)
        self._assert_channel(results, "audit517 hostile target content", "AC20 (b)")
        delivered = [x for x in results if x["rc"] == 0 and x["content"] == "audit517 hostile target content"]
        for x in delivered:
            self.assertEqual(x["source_ref"], HOSTILE_PROOF_REF, "AC20 (b): the offered command must deliver a byte-equal source_ref (%r); the updated row holds %r" % (HOSTILE_PROOF_REF, x["source_ref"]))

    @unittest.skipUnless(os.name == "nt", "the shell channel legs are Windows shell legs")
    def test_long_content_survives_both_shells(self):
        store = self.dir / "long" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        none_id, entry, results = self._exercise(store, STORE_PY, LONG_CONTENT, "session:audit517")
        self._assert_channel(results, LONG_CONTENT, "AC20 (c)")


    @unittest.skipIf(os.name == "nt", "the POSIX control leg runs only on non-Windows")
    def test_posix_shell_delivers_the_content(self):
        """POSIX control -- the offered command must also run under /bin/sh.

        The Windows legs prove the PowerShell / cmd channels; this one keeps
        the POSIX shell honest (the shipped command_prefix is POSIX-shaped
        too), so a fix that only satisfies Windows is caught here.
        """
        store = self.dir / "posix" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        content = "audit517 posix target content"
        none_id, entry = self._fixture(store, STORE_PY, content,
                                       "session:audit517")
        commands = [s for s in _strings(entry) if " update " in s]
        self.assertTrue(commands, "AC20 (posix): the hygiene action must offer at least one runnable command; the entry was %r" % (entry,))
        pristine = store.parent / "pristine.sqlite"
        self._pristine(store, pristine)
        delivered = []
        for command in commands:
            self._restore(store, pristine)
            script = store.parent / "paste.sh"
            script.write_text(command + "\n", encoding="utf-8", newline="\n")
            r = subprocess.run(["/bin/sh", str(script)], cwd=str(store.parent), capture_output=True, text=True, env=_child_env(store), timeout=300, input=content)
            rows = self._updated(store, none_id)
            if r.returncode == 0 and rows and rows[0][1] == content:
                delivered.append(command)
        self.assertTrue(delivered, "AC20 (posix): no offered command ran under /bin/sh and delivered the intended content")


class _SidecarOwnershipCase(_OperatorCase):
    """AC20 (own-a/b/c/d) -- the hygiene sidecars are the TARGET's OWN files.

    An unrelated pre-existing file at either deterministic sidecar path, and
    an orphan owner marker, are UNRELATED USER DATA: hygiene must REFUSE them
    (exit 2, nothing written, the pre-existing bytes untouched).  A target-
    owned pair from an earlier run must be REPLACED, not refused."""

    def _sidecar(self, none_id, directory, kind):
        return directory / (".zmem-hygiene-" + none_id + "-" + kind)

    def _blocked(self, store_path, blocker):
        """Let ``blocker`` squat on the deterministic sidecar paths, then run hygiene."""
        none_id, snapshot, origin, evidence, report = self._prepare(store_path, "audit517 target own content", "session:audit517")
        blocker(none_id, report.parent)
        r = self._run_with(store_path, STORE_PY, "hygiene", "--store", str(snapshot), "--origin-map", str(origin), "--evidence-map", str(evidence), "--out", str(report), "--format", "json")
        return r, none_id, report

    def test_unrelated_sidecar_file_is_refused(self):
        """AC20 (own-a) -- an unrelated pre-existing FILE at the content sidecar
        path (no owner marker): exit 2, the refusal is NAMED, the file stays
        byte-identical and NO report is written."""
        store = self.dir / "own-a" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        squatter = b"audit517 unrelated pre-existing bytes\r\n"
        r, none_id, report = self._blocked(store, lambda mid, directory: self._sidecar(mid, directory, "content.txt").write_bytes(squatter))
        path = self._sidecar(none_id, report.parent, "content.txt")
        out = (r.stdout or "") + (r.stderr or "")
        self.assertEqual(r.returncode, 2, "AC20 (own-a): an unrelated pre-existing sidecar must be REFUSED (exit 2); rc=%r out=%r" % (r.returncode, out[-300:]))
        self.assertIn("pre-existing unrelated sidecar", out, "AC20 (own-a): the refusal must be named; the output was %r" % (out[-300:],))
        self.assertIn(path.name, out, "AC20 (own-a): the refusal must name the offending path; the output was %r" % (out[-300:],))
        self.assertEqual(path.read_bytes(), squatter, "AC20 (own-a): the pre-existing file must be byte-identical afterwards; it holds %r" % (path.read_bytes(),))
        self.assertFalse(report.exists(), "AC20 (own-a): NO report may be written; %r exists" % (report,))
        self.assertFalse(self._sidecar(none_id, report.parent, "source-ref.txt").exists(), "AC20 (own-a): the proof-ref sidecar must not be written either")

    def test_orphan_owner_marker_is_refused(self):
        """AC20 (own-b) -- an ORPHAN owner marker (the marker without its file):
        exit 2 and the marker is left untouched."""
        store = self.dir / "own-b" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        marker_bytes = b"unrelated marker bytes"
        r, none_id, report = self._blocked(store, lambda mid, directory: self._sidecar(mid, directory, "content.txt.owner").write_bytes(marker_bytes))
        marker = self._sidecar(none_id, report.parent, "content.txt.owner")
        out = (r.stdout or "") + (r.stderr or "")
        self.assertEqual(r.returncode, 2, "AC20 (own-b): an orphan owner marker must be REFUSED (exit 2); rc=%r out=%r" % (r.returncode, out[-300:]))
        self.assertIn("owner marker", out, "AC20 (own-b): the refusal must name the orphan marker; the output was %r" % (out[-300:],))
        self.assertEqual(marker.read_bytes(), marker_bytes, "AC20 (own-b): the orphan marker must be untouched; it holds %r" % (marker.read_bytes(),))
        self.assertFalse(report.exists(), "AC20 (own-b): NO report may be written; %r exists" % (report,))
        self.assertFalse(self._sidecar(none_id, report.parent, "content.txt").exists(), "AC20 (own-b): the content sidecar must not be written")

    def test_unrelated_source_ref_sidecar_blocks_both(self):
        """AC20 (own-c) -- an unrelated pre-existing file at the SOURCE-REF
        sidecar path: exit 2 AND the content sidecar was NOT created (both
        destinations are preflighted before either is written)."""
        store = self.dir / "own-c" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        squatter = b"audit517 unrelated source-ref bytes"
        r, none_id, report = self._blocked(store, lambda mid, directory: self._sidecar(mid, directory, "source-ref.txt").write_bytes(squatter))
        ref = self._sidecar(none_id, report.parent, "source-ref.txt")
        out = (r.stdout or "") + (r.stderr or "")
        self.assertEqual(r.returncode, 2, "AC20 (own-c): an unrelated pre-existing proof-ref sidecar must be REFUSED (exit 2); rc=%r out=%r" % (r.returncode, out[-300:]))
        self.assertIn("pre-existing unrelated sidecar", out, "AC20 (own-c): the refusal must be named; the output was %r" % (out[-300:],))
        self.assertEqual(ref.read_bytes(), squatter, "AC20 (own-c): the pre-existing file must be byte-identical afterwards; it holds %r" % (ref.read_bytes(),))
        self.assertFalse(self._sidecar(none_id, report.parent, "content.txt").exists(), "AC20 (own-c): the content sidecar must NOT be created (both destinations are preflighted first)")
        self.assertFalse(report.exists(), "AC20 (own-c): NO report may be written; %r exists" % (report,))

    def test_target_owned_sidecars_are_replaced_not_refused(self):
        """AC20 (own-d) -- a TARGET-OWNED sidecar pair from an earlier run (the
        valid .owner marker naming the same path) must be REPLACED, not
        refused."""
        store = self.dir / "own-d" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        none_id, snapshot, origin, evidence, report = self._prepare(store, "audit517 target own content", "session:audit517")
        args = ("hygiene", "--store", str(snapshot), "--origin-map", str(origin), "--evidence-map", str(evidence), "--out", str(report), "--format", "json")
        r = self._run_with(store, STORE_PY, *args)
        self.assertEqual(r.returncode, 0, "AC20 (own-d): the first hygiene run must succeed; rc=%r out=%r" % (r.returncode, ((r.stdout or "") + (r.stderr or ""))[-300:]))
        content = self._sidecar(none_id, report.parent, "content.txt")
        marker = self._sidecar(none_id, report.parent, "content.txt.owner")
        self.assertTrue(content.exists() and marker.exists(), "AC20 (own-d): the first run must leave a target-owned sidecar pair")
        self.assertEqual(json.loads(marker.read_text(encoding="ascii")).get("path"), str(content), "AC20 (own-d): the owner marker must name the target's own path; it holds %r" % (marker.read_text(encoding="ascii"),))
        content.write_bytes(b"audit517 stale target-owned bytes")
        r = self._run_with(store, STORE_PY, *args)
        out = (r.stdout or "") + (r.stderr or "")
        self.assertEqual(r.returncode, 0, "AC20 (own-d): a target-owned sidecar pair must be REPLACED, not refused; rc=%r out=%r" % (r.returncode, out[-300:]))
        self.assertEqual(content.read_bytes(), b"audit517 target own content", "AC20 (own-d): the stale target-owned sidecar must be replaced by the target's own content; it holds %r" % (content.read_bytes(),))


class _PurgeDefaultCase(_OperatorCase):
    """AC20 (e) -- the default purge backup target."""

    def _seed(self, store_path):
        self._init(store_path)
        ids = {}
        for name, content in (("target", "audit517 purge target content row"), ("control", "audit517 purge control content row")):
            r = self._run(store_path, "add", "--namespace", NS, "--type", "fact", "--content", content, "--signal", "test", "--json")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            ids[name] = json.loads(r.stdout.strip().splitlines()[0])["id"]
        return ids

    def test_purge_default_backup_dir_precedence(self):
        # (1) $ZMEM_BACKUP_DIR set -> THAT directory is scrubbed.
        store = self.dir / "store" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        env_backups = self.dir / "env-backups"
        default_backups = store.parent / "backups"
        ids = self._seed(store)
        for target in (env_backups, default_backups):
            r = self._run(store, "backup", backup_dir=target)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self._run(store, "purge", "--id", ids["target"], "--scrub-backups", backup_dir=env_backups)
        self.assertEqual(r.returncode, 0, "AC20 (e): `purge --scrub-backups` without --out-dir must use $ZMEM_BACKUP_DIR; rc=%r stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        out = (r.stdout or "") + (r.stderr or "")
        self.assertIn(str(env_backups).replace("/", "\\").lower(), out.replace("/", "\\").lower(), "AC20 (e): the purge must NAME the directory it scrubbed (%r); the output was %r" % (env_backups, out[-300:]))
        needle = b"audit517 purge target content row"
        for snap in sorted(env_backups.glob("*.sqlite")):
            self.assertNotIn(needle, snap.read_bytes(), "AC20 (e): $ZMEM_BACKUP_DIR must be scrubbed; %r still holds the target" % snap.name)
        for snap in sorted(default_backups.glob("*.sqlite")):
            self.assertIn(needle, snap.read_bytes(), "AC20 (e): the DEFAULT backup dir must NOT be scrubbed when $ZMEM_BACKUP_DIR is set; %r lost the target" % snap.name)

        # (2) $ZMEM_BACKUP_DIR unset -> <store dir>/backups is scrubbed.
        store2 = self.dir / "store2" / "store.sqlite"
        store2.parent.mkdir(parents=True, exist_ok=True)
        ids2 = self._seed(store2)
        default2 = store2.parent / "backups"
        r = self._run(store2, "backup")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self._run(store2, "purge", "--id", ids2["target"], "--scrub-backups")
        self.assertEqual(r.returncode, 0, "AC20 (e): `purge --scrub-backups` without --out-dir must use <store dir>/backups; rc=%r stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        out = (r.stdout or "") + (r.stderr or "")
        self.assertIn(str(default2).replace("/", "\\").lower(), out.replace("/", "\\").lower(), "AC20 (e): the purge must NAME the directory it scrubbed (%r); the output was %r" % (default2, out[-300:]))
        for snap in sorted(default2.glob("*.sqlite")):
            self.assertNotIn(needle, snap.read_bytes(), "AC20 (e): the default backup dir must be scrubbed; %r still holds the target" % snap.name)
        self.assertEqual(self._q(store2, "SELECT content FROM memory WHERE id=?", (ids2["control"],)), [("audit517 purge control content row",)], "AC20 (e): the control row must survive the purge")

        # (3) no backups present -> the purge succeeds and says so.
        store3 = self.dir / "store3" / "store.sqlite"
        store3.parent.mkdir(parents=True, exist_ok=True)
        ids3 = self._seed(store3)
        r = self._run(store3, "purge", "--id", ids3["target"], "--scrub-backups")
        self.assertEqual(r.returncode, 0, "AC20 (e): a purge with no backups present must still succeed; rc=%r stdout=%r stderr=%r" % (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        out = (r.stdout or "") + (r.stderr or "")
        self.assertIn(str(store3.parent / "backups").replace("/", "\\").lower(), out.replace("/", "\\").lower(), "AC20 (e): the purge must NAME the directory it scrubbed even with no backups; the output was %r" % out[-300:])


# Published pytest entry point (flat node id) + the direct-run entry.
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


def test_shell_channel_and_purge_default():
    """AC20 (#517) pytest entry point; the spec lives on the _ShellChannelCase
    legs (spaced paths, hostile proof_ref, long content) and the
    _PurgeDefaultCase leg (the default purge target).  RED at base."""
    _run_cases([
        (_ShellChannelCase, "test_spaced_paths_offer_both_shells"),
        (_ShellChannelCase, "test_hostile_proof_ref_survives_both_shells"),
        (_ShellChannelCase, "test_long_content_survives_both_shells"),
        (_ShellChannelCase, "test_posix_shell_delivers_the_content"),
        (_PurgeDefaultCase, "test_purge_default_backup_dir_precedence"),
        (_SidecarOwnershipCase, "test_unrelated_sidecar_file_is_refused"),
        (_SidecarOwnershipCase, "test_orphan_owner_marker_is_refused"),
        (_SidecarOwnershipCase, "test_unrelated_source_ref_sidecar_blocks_both"),
        (_SidecarOwnershipCase, "test_target_owned_sidecars_are_replaced_not_refused"),
    ])


if __name__ == "__main__":
    unittest.main()
