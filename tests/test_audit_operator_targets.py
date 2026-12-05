"""Issue #517 acceptance checks: operator command targets and purge targets.

AC5 (``test_shell_roundtrip_and_hygiene``) -- the operator surface.  A
hygiene report's upgrade action must target the row it names and carry THAT
row's own content (not the grounded neighbour's), and the rendered action
must be executable in the operator's shell: pasted into Windows PowerShell and
into cmd it must deliver EXACTLY the intended arguments, including a space,
an apostrophe, an ampersand, a percent-sign variable-like token, embedded
double quotes and non-ASCII text.

AC6 (``test_default_backup_scrub``) -- ``purge --scrub-backups`` must work
against the DEFAULT backup location (no ``--out-dir``): the target's content
must be gone from the default snapshots while a control row survives in both
the live store and the backup.

Every leg drives the REAL ``store.py`` CLI in child processes against
throwaway stores; the module pins ``ZMEM_STORE`` / ``ZMEM_DATA`` /
``ZMEM_BACKUP_DIR`` BEFORE any storelib import and every child re-pins its
own scratch store, so the operator's own store is never touched.

RED at base, GREEN after the fix.

Run: python -X utf8 tests/test_audit_operator_targets.py
"""
from __future__ import annotations

import atexit
import codecs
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
NS = "project:audit517-operator"

# The target row's own content: every shell-hostile class in one string.
HOSTILE_CONTENT = ("audit517 content: a b | it's | a&b | %PATH% | say \"hi\" |"
                   " café—ünïcode 中文")
# The grounded neighbour's content -- it must NEVER be what the action
# writes into the target row.
GROUNDED_CONTENT = "audit517 grounded neighbour content"

# ---------------------------------------------------------------------------
# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import).  The shared helper captures the ORIGINAL
# values once per process and restores them at module teardown.
# ---------------------------------------------------------------------------
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-517-operator-"))
atexit.register(shutil.rmtree, _SCRATCH, True)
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


def _child_env(tmp: Path, backup_dir: bool = True) -> dict:
    """A clean child environment pinned at THIS leg's throwaway store.

    ``backup_dir=False`` leaves ``ZMEM_BACKUP_DIR`` unset so the store's own
    default backup location (<store dir>/backups) is resolved -- the surface
    AC6 drives."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({
        "ZMEM_STORE": str(tmp / "store.sqlite"),
        "ZMEM_DATA": str(tmp),
        "ZMEM_MODELS_DIR": str(tmp / "no-models"),
        "ZMEM_MODEL_AUTODOWNLOAD": "0",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    if backup_dir:
        env["ZMEM_BACKUP_DIR"] = str(tmp / "backups")
    return env


def _oem_encoding() -> str:
    """The console OEM code page -- the encoding a pasted cmd.exe line is
    interpreted in."""
    try:
        import ctypes
        cp = ctypes.windll.kernel32.GetOEMCP()
        return "cp%d" % cp
    except Exception:  # pragma: no cover - non-Windows
        return "utf-8"


class _StoreCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit517-leg-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _run(self, tmp, *args, backup_dir=True):
        return subprocess.run(
            [PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
            capture_output=True, text=True,
            env=_child_env(tmp, backup_dir=backup_dir), timeout=180)

    def _init(self, tmp):
        r = self._run(tmp, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _q(self, tmp, sql, params=()):
        conn = sqlite3.connect(str(tmp / "store.sqlite"))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()


def _mem_row(**over) -> dict:
    row = {"kind": "memory", "id": str(uuid.uuid4()), "namespace": NS,
           "type": "lesson", "content": "audit517 row", "tags": "",
           "source_ref": "", "confidence": 0.7, "signal": "test",
           "valid_from": "", "valid_until": "", "update_of": "",
           "taint": "trusted_internal", "ingestion_ts": "2026-11-01T00:00:00Z",
           "superseded_at": "", "supersede_reason": "", "merged_from": "",
           "trust_score": 0.7, "applied_count": 0, "violated_count": 0,
           "links": []}
    row.update(over)
    return row


class _HygieneFixtureMixin:
    """A store whose hygiene report emits an upgrade action."""

    def _hygiene_action(self, tmp, none_content, grounded_content):
        """Build the fixture, run the real ``store.py hygiene`` report and
        return (none_id, grounded_id, action_text)."""
        self._init(tmp)
        none_id = str(uuid.uuid4())
        grounded_id = str(uuid.uuid4())
        none_row = _mem_row(id=none_id, content=none_content, signal="none",
                            ingestion_ts="2026-11-01T00:00:00Z")
        none_row["links"] = [{"dst": grounded_id, "relation": "supports",
                              "score": 0.6,
                              "created_at": "2026-11-02T00:00:00Z"}]
        grounded_row = _mem_row(id=grounded_id, content=grounded_content,
                                signal="test",
                                ingestion_ts="2026-11-05T00:00:00Z")
        seed = tmp / "seed.jsonl"
        with open(seed, "w", encoding="utf-8", newline="\n") as f:
            for row in (none_row, grounded_row):
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
        r = self._run(tmp, "ingest-jsonl", "--in", str(seed))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        # The hygiene report reads a SNAPSHOT, never the live store.
        snapshot = tmp / "snapshot.sqlite"
        shutil.copyfile(str(tmp / "store.sqlite"), str(snapshot))
        for sidecar in ("-wal", "-shm"):
            src = Path(str(tmp / "store.sqlite") + sidecar)
            if src.exists():
                shutil.copyfile(str(src), str(snapshot) + sidecar)
        origin = tmp / "origin-map.json"
        origin.write_text(json.dumps({none_id: {"origin": "hermes"}}),
                          encoding="utf-8")
        evidence = tmp / "evidence-map.json"
        evidence.write_text(json.dumps([{
            "none_id": none_id, "grounded_id": grounded_id,
            "proof_ref": "session:audit517",
            "justification": "grounded by a later reviewed lesson"}]),
            encoding="utf-8")
        report = tmp / "report.json"
        r = self._run(tmp, "hygiene", "--store", str(snapshot),
                      "--origin-map", str(origin), "--evidence-map",
                      str(evidence), "--out", str(report), "--format", "json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = json.loads(report.read_text(encoding="utf-8"))
        plan = data.get("none_upgrade_plan") or []
        self.assertEqual(len(plan), 1,
                         "the fixture must produce exactly one hygiene action; "
                         "the report was %r" % data)
        entry = plan[0]
        self.assertEqual(Path(entry["content_file"]).read_bytes(), none_content.encode("utf-8"))
        self.assertEqual(Path(entry["source_ref_file"]).read_bytes(), b"session:audit517")
        action = entry["action"]
        self.assertIsInstance(action, str)
        self.assertTrue(action.strip(), "the rendered action must not be empty")
        return none_id, grounded_id, entry


# ---------------------------------------------------------------------------
# AC5 -- the action's TARGET (runs on every platform)
# ---------------------------------------------------------------------------
class _HygieneActionTargetCase(_StoreCase, _HygieneFixtureMixin):

    def test_action_targets_the_none_row_with_its_own_content(self):
        tmp = self.dir / "target"
        tmp.mkdir(parents=True, exist_ok=True)
        none_id, _grounded_id, entry = self._hygiene_action(
            tmp, HOSTILE_CONTENT, GROUNDED_CONTENT)
        action = entry["action"]
        for flag in ("--id", "--content-file", "--signal", "--source-ref-file", "--json"):
            self.assertIn(flag, action)
        self.assertIn(
            none_id, action,
            "AC5 (target): the hygiene action must target the row it names "
            "(%s); the rendered action was %r" % (none_id, action))
        self.assertNotIn(
            GROUNDED_CONTENT, action,
            "AC5 (target): the hygiene action must carry the TARGET row's own "
            "content, never the grounded neighbour's content; the rendered "
            "action was %r" % action)


# ---------------------------------------------------------------------------
# AC5 -- the action's SHELL round-trip (Windows only)
# ---------------------------------------------------------------------------
class _ShellRoundTripCase(_StoreCase, _HygieneFixtureMixin):

    def _paste(self, tmp, action, shell):
        """Write the action as a pasted line into a shell script and run it."""
        if shell == "powershell":
            script = tmp / "paste.ps1"
            script.write_text(action + "\n", encoding="utf-8-sig",
                              newline="\r\n")
            argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy",
                    "Bypass", "-File", str(script)]
        else:
            script = tmp / "paste.cmd"
            # A pasted cmd.exe line is interpreted in the console OEM code
            # page -- encode the script the same way.
            script.write_bytes((action + "\r\n").encode(
                _oem_encoding(), errors="replace"))
            argv = ["cmd.exe", "/d", "/s", "/c", str(script)]
        return subprocess.run(argv, cwd=str(REPO_ROOT), capture_output=True,
                              text=True, env=_child_env(tmp), timeout=180)

    def _updated_row(self, tmp, none_id):
        return self._q(tmp, "SELECT id, content FROM memory"
                            " WHERE superseded_at IS NULL AND update_of=?",
                       (none_id,))

    @unittest.skipUnless(os.name == "nt",
                         "the shell round-trip leg is a Windows shell leg")
    def test_shell_roundtrip_and_hygiene(self):
        for shell in ("powershell", "cmd"):
            tmp = self.dir / shell
            tmp.mkdir(parents=True, exist_ok=True)
            none_id, _grounded_id, entry = self._hygiene_action(
                tmp, HOSTILE_CONTENT, GROUNDED_CONTENT)
            action = entry["action_powershell" if shell == "powershell" else "action_cmd"]
            self.assertTrue(action, "the selected shell must have a supported command")
            r = self._paste(tmp, action, shell)
            rows = self._updated_row(tmp, none_id)
            self.assertEqual(
                len(rows), 1,
                "AC5 (%s): the pasted action must perform exactly one update "
                "of the row it names; the shell exited %r with stdout=%r "
                "stderr=%r" % (shell, r.returncode, r.stdout[-400:],
                               r.stderr[-400:]))
            new_id, new_content = rows[0]
            self.assertEqual(
                new_content, HOSTILE_CONTENT,
                "AC5 (%s): the pasted action must deliver the intended "
                "content byte-equal (space, apostrophe, ampersand, %%PATH%%, "
                "double quotes and non-ASCII included); the new live row "
                "holds %r" % (shell, new_content))
            got = self._run(tmp, "get", "--id", new_id)
            self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
            payload = json.loads(got.stdout)
            self.assertEqual(
                payload.get("content"), HOSTILE_CONTENT,
                "AC5 (%s): `get --id` must read the intended content back; it "
                "returned %r" % (shell, payload.get("content")))
            self.assertEqual(
                self._q(tmp, "SELECT content FROM memory WHERE id=?",
                        (none_id,)), [(HOSTILE_CONTENT,)],
                "AC5 (%s): the named row's own content must be what the "
                "action wrote" % shell)


# ---------------------------------------------------------------------------
# AC6 -- purge --scrub-backups against the DEFAULT backup location
# ---------------------------------------------------------------------------
class _DefaultBackupScrubCase(_StoreCase):

    def test_default_backup_scrub(self):
        tmp = self.dir / "scrub"
        tmp.mkdir(parents=True, exist_ok=True)
        self._init(tmp)
        target_content = "audit517 purge target content row"
        control_content = "audit517 purge control content row"
        target = self._run(tmp, "add", "--namespace", NS, "--type", "fact",
                           "--content", target_content, "--signal", "test",
                           "--json")
        self.assertEqual(target.returncode, 0, target.stdout + target.stderr)
        target_id = json.loads(target.stdout.strip().splitlines()[0])["id"]
        control = self._run(tmp, "add", "--namespace", NS, "--type", "fact",
                            "--content", control_content, "--signal", "test",
                            "--json")
        self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
        control_id = json.loads(control.stdout.strip().splitlines()[0])["id"]

        # A backup in the DEFAULT location (no --out-dir, no
        # ZMEM_BACKUP_DIR): <store dir>/backups.
        backup = self._run(tmp, "backup", backup_dir=False)
        self.assertEqual(backup.returncode, 0, backup.stdout + backup.stderr)
        default_dir = tmp / "backups"
        snaps = sorted(default_dir.glob("store-*.sqlite"))
        self.assertTrue(snaps,
                        "the default backup location must hold a snapshot; "
                        "the backup output was %r" % backup.stdout)
        prerestore = default_dir / "prerestore-20260101T000000Z.sqlite"
        shutil.copyfile(str(snaps[-1]), str(prerestore))

        # The purge scrubs the DEFAULT backups -- no --out-dir.
        r = self._run(tmp, "purge", "--id", target_id, "--scrub-backups",
                      backup_dir=False)
        self.assertEqual(
            r.returncode, 0,
            "AC6: `purge --scrub-backups` must work against the default "
            "backup location without --out-dir; rc=%r stdout=%r stderr=%r"
            % (r.returncode, r.stdout[-400:], r.stderr[-400:]))

        # The target's bytes are gone from every default snapshot.
        needle = target_content.encode("utf-8")
        for snap in sorted(default_dir.glob("*.sqlite")):
            blob = snap.read_bytes()
            for sidecar in ("-wal", "-shm"):
                p = Path(str(snap) + sidecar)
                if p.exists():
                    blob += p.read_bytes()
            self.assertNotIn(
                needle, blob,
                "AC6: the purged target's content must be gone from the "
                "default snapshot %r" % snap.name)
        # The control survives in the backup and in the live store.
        self.assertIn(control_content.encode("utf-8"),
                      snaps[-1].read_bytes(),
                      "AC6: the control row's content must survive in the "
                      "default backup snapshot")
        self.assertEqual(
            self._q(tmp, "SELECT content FROM memory WHERE id=?",
                    (control_id,)), [(control_content,)],
            "AC6: the control row must survive in the live store")
        self.assertEqual(
            self._q(tmp, "SELECT content FROM memory WHERE id=?",
                    (target_id,)), [],
            "AC6: the purged target must be gone from the live store")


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


def test_shell_roundtrip_and_hygiene():
    """AC5 (#517) pytest entry point; the spec lives on the
    _HygieneActionTargetCase leg (the action's target -- every platform) and
    the _ShellRoundTripCase leg (the Windows shell round-trip).  RED at
    base, GREEN after the fix."""
    _run_cases([
        (_HygieneActionTargetCase,
         "test_action_targets_the_none_row_with_its_own_content"),
        (_ShellRoundTripCase, "test_shell_roundtrip_and_hygiene"),
    ])
    if os.name != "nt":
        raise unittest.SkipTest("Windows shell round-trip requires Windows")


def test_default_backup_scrub():
    """AC6 (#517) pytest entry point; the spec lives on
    _DefaultBackupScrubCase.test_default_backup_scrub.  RED at base, GREEN
    after the fix."""
    _run_cases([(_DefaultBackupScrubCase, "test_default_backup_scrub")])


if __name__ == "__main__":
    unittest.main(verbosity=2)
