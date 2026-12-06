"""Issue #517 unit legs for operator channels, purge defaults, and restore hints.

The subprocess legs use throwaway stores and re-pin every child environment;
no test opens the operator's store.
"""
from __future__ import annotations

import atexit
import contextlib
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
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"
PY = sys.executable
NS = "project:audit517-unit"

# Pin the guard before importing any storelib module.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-517-unit-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402

_ENV_KEYS = ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR",
             "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_SESSION",
             "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON")
_ENV_TOKEN = _store_env_pin.acquire(_ENV_KEYS)
os.environ.update({"ZMEM_STORE": str(_SCRATCH / "guard.sqlite"),
                   "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"),
                   "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0",
                   "PYTHONIOENCODING": "utf-8"})
for _key in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0",
             "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_key, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401

import storelib  # noqa: E402
from storelib import backup, hygiene, opcmds  # noqa: E402

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR", "ZCODE_PROJECT_DIR",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_INJECT", "ZMEM_INJECT_TOKEN_BUDGET", "ZMEM_MODEL_AUTODOWNLOAD",
    "ZMEM_MODELS_DIR", "ZMEM_EMBED_PROFILE", "ZMEM_QUERY_CONTEXT",
    "ZMEM_TRANSCRIPT", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON",
    "ZMEM_CROSS_PROJECT", "ZMEM_REMOTE_URL", "ZMEM_CROSS_ENCODER",
    "ZMEM_BACKUP_DIR", "ZMEM_PROMOTION_REVIEW_DIR", "ZMEM_CAPTURE_MODE",
)


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


def _child_env(tmp: Path, backup_dir: Path | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(tmp / "store.sqlite"),
                "ZMEM_DATA": str(tmp),
                "ZMEM_MODELS_DIR": str(tmp / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    if backup_dir is not None:
        env["ZMEM_BACKUP_DIR"] = str(backup_dir)
    return env


def _mem_row(**over) -> dict:
    row = {"kind": "memory", "id": str(uuid.uuid4()), "namespace": NS,
           "type": "lesson", "content": "audit517 unit row", "tags": "",
           "source_ref": "", "confidence": 0.7, "signal": "test",
           "valid_from": "", "valid_until": "", "update_of": "",
           "taint": "trusted_internal", "ingestion_ts": "2026-11-01T00:00:00Z",
           "superseded_at": "", "supersede_reason": "", "merged_from": "",
           "trust_score": 0.7, "applied_count": 0, "violated_count": 0,
           "links": []}
    row.update(over)
    return row


class _UnitCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="audit517-unit-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, *args, backup_dir=None, env_overrides=None):
        env = _child_env(self.tmp, backup_dir)
        if env_overrides:
            env.update({k: str(v) for k, v in env_overrides.items()})
        return subprocess.run([PY, "-X", "utf8", str(STORE_PY), *args],
                              cwd=str(REPO_ROOT), capture_output=True, text=True,
                              env=env, timeout=300)

    def _init(self):
        r = self._run("init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def _add(self, content):
        r = self._run("add", "--namespace", NS, "--type", "fact",
                      "--content", content, "--signal", "test", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads(r.stdout.strip().splitlines()[0])["id"]

    def _rows(self, sql, params=()):
        with sqlite3.connect(str(self.tmp / "store.sqlite")) as conn:
            return conn.execute(sql, params).fetchall()

    def _hygiene(self, *, content="audit517 target own content",
                 proof_ref='session:audit517 %PATH% "quoted"',
                 report=None, env_overrides=None):
        self._init()
        target_id, grounded_id = str(uuid.uuid4()), str(uuid.uuid4())
        target = _mem_row(id=target_id, content=content, signal="none")
        target["links"] = [{"dst": grounded_id, "relation": "supports",
                            "score": 0.6,
                            "created_at": "2026-11-02T00:00:00Z"}]
        grounded = _mem_row(id=grounded_id,
                            content="audit517 grounded neighbour", signal="test",
                            ingestion_ts="2026-11-05T00:00:00Z")
        seed = self.tmp / "seed.jsonl"
        seed.write_text("".join(json.dumps(r) + "\n" for r in (target, grounded)),
                        encoding="utf-8")
        r = self._run("ingest-jsonl", "--in", str(seed))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        snapshot = self.tmp / "snapshot.sqlite"
        shutil.copyfile(self.tmp / "store.sqlite", snapshot)
        origin = self.tmp / "origin.json"
        origin.write_text(json.dumps({target_id: {"origin": "hermes"}}),
                          encoding="utf-8")
        evidence = self.tmp / "evidence.json"
        evidence.write_text(json.dumps([{"none_id": target_id,
                                         "grounded_id": grounded_id,
                                         "proof_ref": proof_ref,
                                         "justification": "later reviewed proof"}]),
                            encoding="utf-8")
        report = report or self.tmp / "report.json"
        r = self._run("hygiene", "--store", str(snapshot), "--origin-map",
                      str(origin), "--evidence-map", str(evidence), "--out",
                      str(report), "--format", "json", env_overrides=env_overrides)
        return r, target_id, report

    def test_sidecar_rerun_replaces_target_files(self):
        # #517: rerunning the same target must replace its deterministic sidecars.
        r, target_id, report = self._hygiene()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        entry = json.loads(report.read_text(encoding="utf-8"))["none_upgrade_plan"][0]
        content_path = Path(entry["content_file"])
        ref_path = Path(entry["source_ref_file"])
        self.assertEqual(content_path.read_text(encoding="utf-8"),
                         "audit517 target own content")
        self.assertEqual(ref_path.read_text(encoding="utf-8"),
                         'session:audit517 %PATH% "quoted"')
        # Rewriting the same deterministic target's evidence must replace, not
        # reject, the target-owned proof-ref sidecar.
        evidence = self.tmp / "evidence.json"
        evidence.write_text(json.dumps([{"none_id": target_id,
                                         "grounded_id": json.loads(
                                             evidence.read_text(encoding="utf-8"))[0]["grounded_id"],
                                         "proof_ref": "session:audit517 rerun",
                                         "justification": "later reviewed proof"}]),
                            encoding="utf-8")
        snapshot = self.tmp / "snapshot.sqlite"
        origin = self.tmp / "origin.json"
        r = self._run("hygiene", "--store", str(snapshot), "--origin-map",
                      str(origin), "--evidence-map", str(evidence), "--out",
                      str(report), "--format", "json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        again = json.loads(report.read_text(encoding="utf-8"))["none_upgrade_plan"][0]
        self.assertEqual(Path(again["source_ref_file"]), ref_path)
        self.assertEqual(ref_path.read_text(encoding="utf-8"),
                         "session:audit517 rerun")

    def test_missing_report_parent_does_not_get_created(self):
        # #517: refusing an unwritable report must not create its parent via sidecars.
        r, _target_id, report = self._hygiene()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        report = Path(report)
        inputs = (self.tmp / "snapshot.sqlite", self.tmp / "origin.json",
                  self.tmp / "evidence.json")
        missing_dir = self.tmp / "missing-report-dir"
        failed = self._run("hygiene", "--store", str(inputs[0]),
                           "--origin-map", str(inputs[1]), "--evidence-map",
                           str(inputs[2]), "--out", str(missing_dir / "report.json"))
        self.assertEqual(failed.returncode, 2, failed.stdout + failed.stderr)
        self.assertFalse(missing_dir.exists())

    def test_unrelated_source_sidecar_does_not_create_content_file(self):
        # #517: validate both deterministic destinations before writing either.
        self._init()
        target_id, grounded_id = str(uuid.uuid4()), str(uuid.uuid4())
        target = _mem_row(id=target_id, content="audit517 target own content",
                          signal="none")
        target["links"] = [{"dst": grounded_id, "relation": "supports",
                            "score": 0.6,
                            "created_at": "2026-11-02T00:00:00Z"}]
        grounded = _mem_row(id=grounded_id, content="audit517 grounded",
                            signal="test", ingestion_ts="2026-11-05T00:00:00Z")
        seed = self.tmp / "seed.jsonl"
        seed.write_text("".join(json.dumps(r) + "\n" for r in (target, grounded)),
                        encoding="utf-8")
        self.assertEqual(self._run("ingest-jsonl", "--in", str(seed)).returncode, 0)
        snapshot = self.tmp / "snapshot.sqlite"
        shutil.copyfile(self.tmp / "store.sqlite", snapshot)
        origin = self.tmp / "origin.json"
        origin.write_text(json.dumps({target_id: {"origin": "hermes"}}), encoding="utf-8")
        evidence = self.tmp / "evidence.json"
        evidence.write_text(json.dumps([{"none_id": target_id,
                                         "grounded_id": grounded_id,
                                         "proof_ref": "session:audit517",
                                         "justification": "proof"}]), encoding="utf-8")
        content_path = self.tmp / (".zmem-hygiene-" + target_id + "-content.txt")
        ref_path = self.tmp / (".zmem-hygiene-" + target_id + "-source-ref.txt")
        ref_path.write_text("unrelated bytes", encoding="utf-8")
        report = self.tmp / "report.json"
        result = self._run("hygiene", "--store", str(snapshot), "--origin-map",
                           str(origin), "--evidence-map", str(evidence), "--out",
                           str(report), "--format", "json")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("pre-existing unrelated sidecar", result.stderr)
        self.assertFalse(report.exists())
        self.assertFalse(content_path.exists())
        self.assertEqual(ref_path.read_text(encoding="utf-8"), "unrelated bytes")

    def test_unrelated_owner_marker_is_refused(self):
        # #517: an orphaned owner-marker path is still unrelated user data.
        self._init()
        target_id, grounded_id = str(uuid.uuid4()), str(uuid.uuid4())
        target = _mem_row(id=target_id, content="audit517 target own content",
                          signal="none")
        target["links"] = [{"dst": grounded_id, "relation": "supports",
                            "score": 0.6,
                            "created_at": "2026-11-02T00:00:00Z"}]
        grounded = _mem_row(id=grounded_id, content="audit517 grounded",
                            signal="test", ingestion_ts="2026-11-05T00:00:00Z")
        seed = self.tmp / "seed.jsonl"
        seed.write_text("".join(json.dumps(r) + "\n" for r in (target, grounded)),
                        encoding="utf-8")
        self.assertEqual(self._run("ingest-jsonl", "--in", str(seed)).returncode, 0)
        snapshot = self.tmp / "snapshot.sqlite"
        shutil.copyfile(self.tmp / "store.sqlite", snapshot)
        origin = self.tmp / "origin.json"
        origin.write_text(json.dumps({target_id: {"origin": "hermes"}}), encoding="utf-8")
        evidence = self.tmp / "evidence.json"
        evidence.write_text(json.dumps([{"none_id": target_id,
                                         "grounded_id": grounded_id,
                                         "proof_ref": "session:audit517",
                                         "justification": "proof"}]), encoding="utf-8")
        marker = self.tmp / (".zmem-hygiene-" + target_id + "-content.txt.owner")
        marker.write_text("unrelated marker bytes", encoding="ascii")
        report = self.tmp / "report.json"
        result = self._run("hygiene", "--store", str(snapshot), "--origin-map",
                           str(origin), "--evidence-map", str(evidence), "--out",
                           str(report), "--format", "json")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(marker.read_text(encoding="ascii"), "unrelated marker bytes")
        self.assertFalse((self.tmp / (".zmem-hygiene-" + target_id + "-content.txt")).exists())

    def test_unrelated_deterministic_sidecar_is_refused(self):
        # #517: a file at the target's deterministic path is never clobbered.
        self._init()
        target_id, grounded_id = str(uuid.uuid4()), str(uuid.uuid4())
        target = _mem_row(id=target_id, content="audit517 target own content",
                          signal="none")
        target["links"] = [{"dst": grounded_id, "relation": "supports",
                            "score": 0.6,
                            "created_at": "2026-11-02T00:00:00Z"}]
        grounded = _mem_row(id=grounded_id, content="audit517 grounded",
                            signal="test", ingestion_ts="2026-11-05T00:00:00Z")
        seed = self.tmp / "seed.jsonl"
        seed.write_text("".join(json.dumps(r) + "\n" for r in (target, grounded)),
                        encoding="utf-8")
        self.assertEqual(self._run("ingest-jsonl", "--in", str(seed)).returncode, 0)
        snapshot = self.tmp / "snapshot.sqlite"
        shutil.copyfile(self.tmp / "store.sqlite", snapshot)
        origin = self.tmp / "origin.json"
        origin.write_text(json.dumps({target_id: {"origin": "hermes"}}), encoding="utf-8")
        evidence = self.tmp / "evidence.json"
        evidence.write_text(json.dumps([{"none_id": target_id,
                                         "grounded_id": grounded_id,
                                         "proof_ref": "session:audit517",
                                         "justification": "proof"}]), encoding="utf-8")
        unrelated = self.tmp / (".zmem-hygiene-" + target_id + "-content.txt")
        unrelated.write_text("unrelated pre-existing bytes", encoding="utf-8")
        report = self.tmp / "report.json"
        r = self._run("hygiene", "--store", str(snapshot), "--origin-map",
                      str(origin), "--evidence-map", str(evidence), "--out",
                      str(report), "--format", "json")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn(str(unrelated), r.stderr)
        self.assertEqual(unrelated.read_text(encoding="utf-8"),
                         "unrelated pre-existing bytes")
        self.assertFalse(report.exists())

    def test_no_safe_sidecar_location_is_named_refusal(self):
        # #517: fail closed when report, ZMEM_DATA, and temp paths are unsafe.
        unsafe = self.tmp / 'unsafe%!^"'
        with mock.patch.dict(os.environ, {"ZMEM_DATA": str(unsafe)}), \
                mock.patch.object(hygiene.tempfile, "gettempdir",
                                  return_value=str(unsafe)):
            with self.assertRaisesRegex(ValueError, "safe.*sidecar|sidecar.*safe"):
                hygiene._sidecar_directory(unsafe / "report.json")

    def test_update_file_flags_refuse_conflicts_missing_and_bad_utf8(self):
        # #517: file-channel refusals leave target rows untouched and name errors.
        self._init()
        target = self._add("audit517 update target")
        good = self.tmp / "good.txt"
        good.write_text("new content", encoding="utf-8")
        ref = self.tmp / "good.ref"
        ref.write_text("session:audit517", encoding="utf-8")
        bad = self.tmp / "bad.txt"
        bad.write_bytes(b"\xff\xfe")
        baseline = self._rows("SELECT id, content, superseded_at FROM memory")
        cases = [
            (["--content", "inline", "--content-file", str(good)], "not allowed"),
            (["--content-file", str(self.tmp / "missing.txt")], "content-file"),
            (["--content-file", str(bad)], "utf-8"),
            (["--content", "-", "--content-file", str(good)], "not allowed"),
            (["--source-ref", "inline", "--source-ref-file", str(ref),
              "--content", "new content"], "not allowed"),
        ]
        for args, marker in cases:
            with self.subTest(args=args):
                r = self._run("update", "--id", target, *args)
                self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
                self.assertIn(marker, (r.stdout + r.stderr).lower())
                self.assertEqual(self._rows("SELECT id, content, superseded_at FROM memory"),
                                 baseline)
        # #517: the source-ref reader must name its decoding failure too.
        r = self._run("update", "--id", target, "--content", "new content",
                      "--source-ref-file", str(bad))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("utf-8", (r.stdout + r.stderr).lower())
        self.assertEqual(self._rows("SELECT id, content, superseded_at FROM memory"),
                         baseline)

    def test_file_source_ref_uses_reserved_warning_path(self):
        # #517: file refs pass through the inline reserved-ref validator.
        self._init()
        target = self._add("audit517 reserved-ref target")
        ref = self.tmp / "reserved.ref"
        ref.write_text("organize:audit517", encoding="utf-8")
        file_result = self._run("update", "--id", target, "--content",
                                "file channel update", "--source-ref-file", str(ref),
                                "--json")
        self.assertEqual(file_result.returncode, 0,
                         file_result.stdout + file_result.stderr)
        self.assertIn("reserved", file_result.stderr.lower())
        self.assertEqual(self._rows("SELECT source_ref FROM memory WHERE update_of=?",
                                    (target,)), [("organize:audit517",)])

    @unittest.skipUnless(os.name == "nt", "Windows shell rendering only")
    def test_spaced_interpreter_gets_distinct_per_shell_commands(self):
        # #517: a quoted cmd executable is not directly invokable in PowerShell.
        test_dir = Path(tempfile.mkdtemp(prefix="audit517-spaced-render-"))
        self.addCleanup(shutil.rmtree, test_dir, ignore_errors=True)
        with mock.patch.object(opcmds.sys, "executable",
                               r"C:\Program Files\Python311\python.exe"):
            rendered = hygiene._upgrade_command(
                none_id=str(uuid.uuid4()), content="y", signal="none", proof_ref="z",
                report_path=test_dir / "report.json")
        commands = {entry["shell"]: entry["command"]
                    for entry in rendered["commands"]}
        self.assertTrue(commands["cmd"].startswith('"C:\\Program Files'))
        self.assertTrue(commands["PowerShell"].startswith("& 'C:\\Program Files"))

    def test_cmd_unexpressible_interpreter_is_not_both(self):
        # #517: an unsafe executable path must never claim cmd/both support.
        with mock.patch.object(opcmds.sys, "executable",
                               r"C:\unsafe!path\python.exe"):
            rendered = opcmds.render_command([opcmds.sys.executable,
                                               str(STORE_PY), "update"])
        self.assertEqual(rendered["action_cmd"], "")
        self.assertNotEqual(rendered["shell"], "both")
        self.assertTrue(rendered["action_powershell"].startswith("& "))

    def test_shell_arguments_fail_closed_and_quote_curly_apostrophe(self):
        self.assertFalse(opcmds._cmd_token_supported("path%NAME%"))
        self.assertFalse(opcmds._cmd_token_supported("two\nlines"))
        self.assertEqual(opcmds.shell_token("a\u2019b", "powershell"), "'a\u2019\u2019b'")
        with mock.patch.object(opcmds.os, "name", "nt"):
            rendered = opcmds.render_command([r"C:\Python\python.exe", "cost-$5.txt"])
        self.assertEqual(rendered["shell"], "PowerShell")
        self.assertTrue(rendered["action_cmd"])

    def test_non_uuid_sidecar_names_are_stable_safe_digests(self):
        result = hygiene._upgrade_command("lesson-\u00e9", "content", "test", "ref",
                                          report_path=self.tmp / "report.json")
        content_path = Path(result["content_file"])
        self.assertEqual(content_path.parent, self.tmp)
        self.assertTrue(content_path.name.startswith(".zmem-hygiene-sha256-"))
        self.assertEqual(content_path.read_bytes(), b"content")

    def test_owned_marker_after_interruption_can_be_reused(self):
        path = self.tmp / "recoverable-sidecar.txt"
        owner = path.with_suffix(path.suffix + ".owner")
        owner.write_text(json.dumps({"path": str(path), "issue": 517}), encoding="ascii")
        hygiene._write_sidecar(path, "recovered")
        self.assertEqual(path.read_bytes(), b"recovered")

    def test_report_cannot_alias_a_sidecar(self):
        target = str(uuid.uuid4())
        for suffix in ("-content.txt", "-content.txt.owner"):
            with self.subTest(suffix=suffix):
                report = self.tmp / (".zmem-hygiene-" + target + suffix)
                with self.assertRaisesRegex(hygiene.SidecarError, "aliases"):
                    hygiene._upgrade_command(target, "content", "test", "ref", report_path=report)
                self.assertFalse(report.exists())

    def test_purge_scrub_default_and_no_backups(self):
        # #517: omitted --out-dir follows env, then store-local default.
        self._init()
        target = self._add("audit517 purge target")
        env_backups = self.tmp / "env-backups"
        r = self._run("purge", "--id", target, "--scrub-backups",
                      backup_dir=env_backups)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(str(env_backups), r.stderr + r.stdout)
        self.assertIn("no", (r.stderr + r.stdout).lower())
        self.assertFalse(env_backups.exists())

        self._init()
        target = self._add("audit517 purge default target")
        r = self._run("purge", "--id", target, "--scrub-backups")
        default_dir = self.tmp / "backups"
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(str(default_dir), r.stderr + r.stdout)
        self.assertIn("no", (r.stderr + r.stdout).lower())

    @unittest.skipUnless(os.name == "nt", "PowerShell and cmd are Windows shell legs")
    def test_backup_rollback_hints_execute_in_both_shells(self):
        # #517: injected automatic-rollback and put-back failures emit runnable hints.
        self._init()
        self._add("audit517 restore source row")
        backups = self.tmp / "backups"
        r = self._run("backup", backup_dir=backups)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        snapshot = sorted(backups.glob("store-*.sqlite"))[-1]

        saved = {k: os.environ.get(k) for k in _ENV_KEYS}
        try:
            os.environ.update({"ZMEM_STORE": str(self.tmp / "store.sqlite"),
                               "ZMEM_DATA": str(self.tmp),
                               "ZMEM_BACKUP_DIR": str(backups),
                               "ZMEM_MODELS_DIR": str(self.tmp / "no-models"),
                               "ZMEM_MODEL_AUTODOWNLOAD": "0"})
            storelib._refresh_env_state()
            self._add("audit517 restore live row")
            # Fault after the staged swap, then again while installing rollback.
            real_replace = os.replace
            state = {"swapped": False, "rollback_failed": False}
            live = os.path.abspath(str(self.tmp / "store.sqlite"))

            def fail_rollback(src, dst, *args, **kwargs):
                if os.path.abspath(os.fspath(dst)) == live:
                    if not state["swapped"]:
                        real_replace(src, dst, *args, **kwargs)
                        state["swapped"] = True
                        raise RuntimeError("#517 injected after-swap fault")
                    state["rollback_failed"] = True
                    raise OSError("#517 injected rollback fault")
                return real_replace(src, dst, *args, **kwargs)

            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(backup.os, "replace", side_effect=fail_rollback), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = backup.cmd_restore(from_path=str(snapshot), force=True)
            self.assertEqual(rc, 1)
            self.assertTrue(state["swapped"] and state["rollback_failed"])
            lines = [line for line in err.getvalue().splitlines()
                     if "roll back by hand (" in line]
            self.assertTrue(lines, err.getvalue())
            commands = {
                line.split("roll back by hand (", 1)[1].split(") with", 1)[0]:
                line.split(") with", 1)[1].strip()
                for line in lines
            }
            for shell in ("PowerShell", "cmd"):
                command = commands["both" if "both" in commands else shell]
                with self.subTest(shell=shell):
                    paste = self.tmp / ("hint-" + shell + (".ps1" if shell == "PowerShell" else ".cmd"))
                    if shell == "PowerShell":
                        paste.write_text(command + "\n", encoding="utf-8-sig",
                                         newline="\r\n")
                        argv = ["powershell.exe", "-NoProfile", "-ExecutionPolicy",
                                "Bypass", "-File", str(paste)]
                    else:
                        paste.write_bytes((command + "\r\n").encode(
                    "mbcs", errors="replace"))
                        argv = ["cmd.exe", "/d", "/s", "/c", str(paste)]
                    proc = subprocess.run(argv, cwd=str(self.tmp), capture_output=True,
                                          text=True, env=_child_env(self.tmp, backups),
                                          timeout=300)
                    self.assertEqual(proc.returncode, 0,
                                     proc.stdout + proc.stderr)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            storelib._refresh_env_state()


def _run_cases(case_methods):
    failures = []
    for method in case_methods:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(
            unittest.TestSuite([_UnitCase(method)]))
        if not result.wasSuccessful():
            failures.append(f"_UnitCase.{method}:\n{stream.getvalue()}")
    if failures:
        raise AssertionError("#517 unit leg(s) failed:\n" + "\n".join(failures))


def test_operator_channel_unit():
    """#517 regression legs for sidecars, files, hints, and purge defaults."""

    _run_cases([
        "test_sidecar_rerun_replaces_target_files",
        "test_unrelated_deterministic_sidecar_is_refused",
        "test_no_safe_sidecar_location_is_named_refusal",
        "test_update_file_flags_refuse_conflicts_missing_and_bad_utf8",
        "test_file_source_ref_uses_reserved_warning_path",
        "test_cmd_unexpressible_interpreter_is_not_both",
        "test_purge_scrub_default_and_no_backups",
        "test_backup_rollback_hints_execute_in_both_shells",
    ])


if __name__ == "__main__":
    unittest.main()
