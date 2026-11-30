"""Issue #517 AC23 acceptance check: the operator shell/argument channel
edges (hostile refs, non-ASCII paths, full-cap content, the new file flags).

AC23 (``test_ref_channel_and_sidecar_safety``) -- #517 AC1 / 7-H / 7-J through
the REAL ``store.py`` CLI and the REAL shells; every leg's contract is in its
own docstring below.  (a)-(d) and (crlf) are RED at base; the backup
rollback-hint leg (7-J) has NO public trigger at base.
Run: python -X utf8 tests/test_audit_operator_channel_edges.py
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
NS = "project:audit517-operator-edges"
GROUNDED_CONTENT = "audit517 grounded neighbour content"
HOSTILE_PROOF_REF = "session:audit523 %PATH% \"quoted\" it's caf\u00e9"
FULL_CAP_CHARS = 65536
FULL_CAP_CONTENT = (
    ("AC23 full cap line one\r\n\"quoted\" and 'apostrophe' caf\u00e9 "
     "\u4e2d\u6587\r\n") * (FULL_CAP_CHARS // 60 + 2))[:FULL_CAP_CHARS]

# Module-top env pin (before ANY storelib import -- storelib freezes
# STORE_PATH at first import); the shared helper restores the originals.
_SCRATCH = Path(tempfile.mkdtemp(prefix="zmem-517-operator-edges-"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import _store_env_pin  # noqa: E402  (shared pin/restore helper)

_ENV_TOKEN = _store_env_pin.acquire(
    ("ZMEM_STORE", "ZMEM_DATA", "ZMEM_BACKUP_DIR", "ZMEM_MODELS_DIR", "ZMEM_MODEL_AUTODOWNLOAD",
     "PYTHONIOENCODING", "ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"))


def tearDownModule():  # noqa: N802 - unittest hook
    _store_env_pin.release(_ENV_TOKEN)


@atexit.register
def _release_env_at_exit():
    _store_env_pin.release(_ENV_TOKEN)


os.environ.update({"ZMEM_STORE": str(_SCRATCH / "store.sqlite"), "ZMEM_DATA": str(_SCRATCH),
                   "ZMEM_BACKUP_DIR": str(_SCRATCH / "backups"), "ZMEM_MODELS_DIR": str(_SCRATCH / "no-models"),
                   "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8"})
for _k in ("ZMEM_SESSION", "ZMEM_SESSION_ID", "ZMEM_TIER0", "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON"):
    os.environ.pop(_k, None)
sys.path.insert(0, str(SCRIPTS_DIR))
import _store_guard  # noqa: E402,F401  (issue #244 isolation guard)

_STRIP_ENV = (
    "ZMEM_STORE", "ZMEM_DATA", "ZMEM_HOME", "ZMEM_NAMESPACE", "ZMEM_HOST",
    "ZMEM_SESSION", "ZMEM_SESSION_ID", "CLAUDE_SESSION_ID", "ZCODE_SESSION_ID",
    "ZMEM_MODEL_AUTODOWNLOAD", "ZMEM_MODELS_DIR", "ZMEM_BACKUP_DIR",
    "ZMEM_CAPTURE_MODE", "ZMEM_PROMOTION_REVIEW_DIR", "ZMEM_TIER0",
    "ZMEM_SKILLS_DIRS", "ZMEM_PYTHON", "ZMEM_PROJECT_DIR", "CLAUDE_PROJECT_DIR",
    "ZCODE_PROJECT_DIR")


def _child_env(store_path: Path) -> dict:
    """A clean child environment pinned at THIS leg's throwaway store."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV}
    env.update({"ZMEM_STORE": str(store_path), "ZMEM_DATA": str(store_path.parent),
                "ZMEM_MODELS_DIR": str(store_path.parent / "no-models"),
                "ZMEM_MODEL_AUTODOWNLOAD": "0", "PYTHONIOENCODING": "utf-8",
                "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def _strings(value):
    """Every string value inside a nested structure."""
    if isinstance(value, str):
        yield value
    else:
        items = value.values() if isinstance(value, dict) else (value if isinstance(value, (list, tuple)) else ())
        for item in items:
            yield from _strings(item)


def _mem_row(**over) -> dict:
    """One JSONL memory row (the shape the ingest lane accepts)."""
    row = {"kind": "memory", "id": str(uuid.uuid4()), "namespace": NS,
           "type": "lesson", "content": "audit517 row", "tags": "",
           "source_ref": "", "confidence": 0.7, "signal": "test",
           "valid_from": "", "valid_until": "", "update_of": "",
           "taint": "trusted_internal", "ingestion_ts": "2026-11-01T00:00:00Z",
           "superseded_at": "", "supersede_reason": "", "merged_from": "",
           "trust_score": 0.7, "applied_count": 0, "violated_count": 0, "links": []}
    row.update(over)
    return row


def _json_out(stdout: str):
    """Parse the JSON document a command printed (the LAST LINE is not it)."""
    text = (stdout or "").strip()
    start = min([i for i in (text.find("{"), text.find("[")) if i >= 0] or [-1])
    if start < 0:
        raise ValueError("no JSON document in %r" % (stdout,))
    return json.loads(text[start:])


class _OperatorEdgeCase(unittest.TestCase):
    """AC23 -- the operator shell/argument channel edges."""

    maxDiff = None
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="audit517-operator-edges-"))
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self._seq = 0

    # -- helpers ---------------------------------------------------------
    def _run(self, store_path, *args):
        return subprocess.run([PY, "-X", "utf8", str(STORE_PY), *args], cwd=str(REPO_ROOT),
                              capture_output=True, text=True, env=_child_env(store_path), timeout=300)
    def _init(self, store_path):
        r = self._run(store_path, "init")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
    def _add(self, store_path, content):
        """Add one ordinary row and return its id."""
        r = self._run(store_path, "add", "--namespace", NS, "--type", "fact",
                      "--content", content, "--signal", "test", "--json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return _json_out(r.stdout)["id"]
    def _q(self, store_path, sql, params=()):
        conn = sqlite3.connect(str(store_path))
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    def _dump(self, store_path):
        return self._q(store_path, "SELECT id, content, superseded_at, "
                                  "update_of FROM memory ORDER BY id")
    def _copy_store(self, store_path, dest):
        shutil.copyfile(str(store_path), str(dest))
        for side in ("-wal", "-shm"):
            src = Path(str(store_path) + side)
            if src.exists():
                shutil.copyfile(str(src), str(dest) + side)
    def _oem_encoding(self) -> str:
        try:
            import ctypes
            return "cp%d" % ctypes.windll.kernel32.GetOEMCP()
        except Exception:  # pragma: no cover - non-Windows
            return "utf-8"
    def _paste(self, store_path, work, command, shell):
        """Write the command as a pasted line into a shell script and run it.

        The paste script lives in a SPACE-FREE directory (a spaced directory
        splits the pasted line -- a harness artefact); the cmd script uses
        the console OEM code page (an unrepresentable path is the "a
        directory cmd cannot address" case under test)."""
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
        return subprocess.run(argv, cwd=str(work), capture_output=True, text=True,
                              env=_child_env(store_path), timeout=300)
    def _updated(self, store_path, none_id):
        rows = self._q(store_path, "SELECT id, content, source_ref FROM memory WHERE "
                                   "superseded_at IS NULL AND update_of=?", (none_id,))
        return rows[0] if rows else None
    def _fixture(self, store_path, none_content, proof_ref, report_path=None):
        """Build the hygiene fixture and run the REAL hygiene report."""
        self._init(store_path)
        none_id, grounded_id = str(uuid.uuid4()), str(uuid.uuid4())
        none_row = _mem_row(id=none_id, content=none_content, signal="none",
                            ingestion_ts="2026-11-01T00:00:00Z")
        none_row["links"] = [{"dst": grounded_id, "relation": "supports",
                              "score": 0.6, "created_at": "2026-11-02T00:00:00Z"}]
        grounded = _mem_row(id=grounded_id, content=GROUNDED_CONTENT,
                            signal="test", ingestion_ts="2026-11-05T00:00:00Z")
        seed = store_path.parent / "seed.jsonl"
        with open(seed, "w", encoding="utf-8", newline="\n") as handle:
            handle.write("".join(json.dumps(r, ensure_ascii=False) + "\n"
                                 for r in (none_row, grounded)))
        r = self._run(store_path, "ingest-jsonl", "--in", str(seed))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        snapshot = store_path.parent / "snapshot.sqlite"
        self._copy_store(store_path, snapshot)
        origin = store_path.parent / "origin-map.json"
        origin.write_text(json.dumps({none_id: {"origin": "hermes"}}),
                          encoding="utf-8")
        evidence = store_path.parent / "evidence-map.json"
        evidence.write_text(json.dumps([{"none_id": none_id, "grounded_id": grounded_id,
                                         "proof_ref": proof_ref,
                                         "justification": "grounded by a later reviewed lesson"}]), encoding="utf-8")
        if report_path is None:
            report_path = store_path.parent / "report.json"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        r = self._run(store_path, "hygiene", "--store", str(snapshot), "--origin-map", str(origin),
                      "--evidence-map", str(evidence), "--out", str(report_path), "--format", "json")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        data = _json_out(report_path.read_text(encoding="utf-8"))
        plan = data.get("none_upgrade_plan") or []
        self.assertEqual(len(plan), 1,
                         "AC23: the fixture must produce exactly one hygiene action; the report was %r" % (data,))
        return none_id, plan[0]
    def _commands(self, entry):
        """Every command-shaped value in the hygiene entry."""
        return [text for text in _strings(entry) if isinstance(text, str)
                and (" update " in text or ("update" in text and "--id" in text))]
    def _assert_labels(self, entry):
        """The entry must label which shell each offered command is for."""
        labels = {str(v).strip().lower() for v in _strings(entry) if isinstance(v, str)}
        self.assertTrue(
            labels & {"powershell", "cmd", "both"},
            "AC23: the hygiene action must LABEL which shell each offered "
            "command is for (PowerShell / cmd / both); the entry was %r" % (entry,))
    def _shell_leg(self, store_path, content, proof_ref, report_path=None):
        """Build the fixture, run EVERY offered command in BOTH shells."""
        none_id, entry = self._fixture(store_path, content, proof_ref,
                                       report_path)
        commands = self._commands(entry)
        self.assertTrue(commands,
                        "AC23: the hygiene action must offer at least one "
                        "runnable command; the entry was %r" % (entry,))
        pristine = store_path.parent / "pristine.sqlite"
        self._copy_store(store_path, pristine)
        results = []
        for command in commands:
            for shell in ("powershell", "cmd"):
                self._copy_store(pristine, store_path)
                r = self._paste(store_path, store_path.parent, command, shell)
                row = self._updated(store_path, none_id)
                results.append({"command": command, "shell": shell,
                                "rc": r.returncode,
                                "content": row[1] if row else None,
                                "source_ref": row[2] if row else None})
        return entry, results
    def _assert_delivered(self, results, expected_content, expected_ref, label):
        """One offered command must run in EACH shell and deliver content
        AND source_ref byte-equal."""
        for shell in ("powershell", "cmd"):
            good = [x for x in results if x["shell"] == shell and x["rc"] == 0
                    and x["content"] == expected_content
                    and x["source_ref"] == expected_ref]
            self.assertTrue(
                good,
                "%s: no offered command ran in %s and delivered byte-equal "
                "content AND source_ref; the runs were %r"
                % (label, shell, [(x["shell"], x["rc"], x["content"],
                                    x["source_ref"]) for x in results]))
    @unittest.skipUnless(os.name == "nt", "the shell channel legs are Windows shell legs")
    def test_hostile_non_ascii_source_ref_survives_both_shells(self):
        """A proof ref carrying ``%PATH%``, an embedded double quote, an
        apostrophe and non-ASCII text must be delivered byte-equal in
        PowerShell AND in cmd (AC23 (a))."""
        store = self.dir / "hostile" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        content = "audit523 hostile target content"
        entry, results = self._shell_leg(store, content, HOSTILE_PROOF_REF)
        self._assert_delivered(results, content, HOSTILE_PROOF_REF, "AC23 (a)")
        self._assert_labels(entry)
    @unittest.skipUnless(os.name == "nt", "the shell channel legs are Windows shell legs")
    def test_non_ascii_report_directory_survives_both_shells(self):
        """The report lives in a directory whose path carries non-ASCII
        characters and a space: the offered commands must still deliver
        byte-equal content and source_ref in BOTH shells (AC23 (b))."""
        store = self.dir / "store" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        report_dir = self.dir / "rapport caf\u00e9 \u4e2d\u6587 dir"
        report_dir.mkdir(parents=True, exist_ok=True)
        content = "audit523 non ascii report dir content"
        entry, results = self._shell_leg(store, content, HOSTILE_PROOF_REF,
                                         report_dir / "report.json")
        self._assert_delivered(results, content, HOSTILE_PROOF_REF, "AC23 (b)")
        self._assert_labels(entry)
    @unittest.skipUnless(os.name == "nt", "the shell channel legs are Windows shell legs")
    def test_full_cap_content_with_crlf_survives_both_shells(self):
        """The largest content the store accepts, mixing CRLF, quotes and
        non-ASCII, must be delivered byte-equal -- the store's own
        normalization applies equally on both sides, so the pasted row is
        compared with a DIRECT update of the same content (AC23 (c))."""
        store = self.dir / "fullcap" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        entry, results = self._shell_leg(store, FULL_CAP_CONTENT,
                                         "session:audit523 plain")
        baseline_store = self.dir / "fullcap" / "baseline.sqlite"  # the DIRECT-update baseline
        self._copy_store(store, baseline_store)
        none_id = self._q(store, "SELECT id FROM memory WHERE signal='none' "
                                 "AND superseded_at IS NULL")[0][0]
        content_file = self.dir / "fullcap" / "content.txt"
        content_file.write_text(FULL_CAP_CONTENT, encoding="utf-8", newline="")
        r = self._run(baseline_store, "update", "--id", none_id,
                      "--content-file", str(content_file))
        self.assertEqual(
            r.returncode, 0,
            "AC23 (c): the baseline -- a direct update of the same content "
            "through the file channel -- must succeed; rc=%r stderr=%r"
            % (r.returncode, r.stderr[-300:]))
        baseline = self._q(baseline_store, "SELECT content FROM memory WHERE update_of=?", (none_id,))
        self.assertTrue(baseline, "AC23 (c): the baseline update must write a replacement row")
        expected = baseline[0][0]
        for shell in ("powershell", "cmd"):
            good = [x for x in results if x["shell"] == shell and x["rc"] == 0
                    and x["content"] == expected]
            self.assertTrue(
                good,
                "AC23 (c): no offered command ran in %s and delivered the "
                "full-cap content byte-equal (the store's own normalization "
                "applies equally on both sides); the runs were %r"
                % (shell, [(x["shell"], x["rc"], (x["content"] or "")[:40]) for x in results]))
        self.assertIn(
            expected, (FULL_CAP_CONTENT, FULL_CAP_CONTENT.replace(chr(13) + chr(10), chr(10))),
            "AC23 (c): the stored content must be the target row's own content "
            "after the store's own line-ending normalization; it starts %r"
            % (expected[:60],))
        self._assert_labels(entry)
    def test_update_file_flags_are_exclusive_and_validated(self):
        """``--content-file`` / ``--source-ref-file`` are accepted alone,
        refuse their non-file twins, a missing file and a non-UTF-8 file --
        writing NOTHING in every refusal (AC23 (d))."""
        store = self.dir / "flags" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        self._init(store)
        row_id = self._add(store, "audit523 flag target row")
        target = self._add(store, "audit523 refusal target row")
        good = self.dir / "flags" / "good.txt"
        good.write_text("audit523 file channel content", encoding="utf-8")
        ref = self.dir / "flags" / "good.ref"
        ref.write_text("session:audit523 file-ref", encoding="utf-8")
        bad = self.dir / "flags" / "bad.bin"
        bad.write_bytes(b"\xff\xfe\xfd")
        bad_ref = self.dir / "flags" / "bad.ref"
        bad_ref.write_bytes(b"\xff\xfe\xfd")
        # (1) POSITIVE: the flag alone must perform the update (an argparse
        # refusal would otherwise satisfy every refusal leg below).
        r = self._run(store, "update", "--id", row_id, "--content-file", str(good))
        self.assertEqual(
            r.returncode, 0,
            "AC23 (d): `update --content-file <path>` alone must perform the "
            "update (rc=%r stderr=%r)" % (r.returncode, r.stderr[-300:]))
        stored = self._q(store, "SELECT content FROM memory WHERE update_of=?", (row_id,))
        self.assertTrue(stored, "AC23 (d): the file-channel update must write its replacement row")
        self.assertEqual(stored[0][0], "audit523 file channel content",
                         "AC23 (d): the file channel must deliver the file's content byte-equal; the row holds %r"
                         % (stored[0][0],))
        flags = self.dir / "flags"
        refusals = [
            (["--content", "inline", "--content-file", str(good)], "`--content` with `--content-file`"),
            (["--content-file", str(flags / "missing.txt")], "a MISSING `--content-file`"),
            (["--content-file", str(bad)], "a `--content-file` NOT valid UTF-8"),
            (["--content-file", str(good), "--source-ref", "inline", "--source-ref-file", str(ref)],
             "`--source-ref` with `--source-ref-file`"),
            (["--content-file", str(good), "--source-ref-file", str(flags / "missing.ref")],
             "a MISSING `--source-ref-file`"),
            (["--content-file", str(good), "--source-ref-file", str(bad_ref)], "a `--source-ref-file` NOT valid UTF-8"),
        ]
        for args, why in refusals:
            before = self._dump(store)
            r = self._run(store, "update", "--id", target, *args)
            self.assertNotEqual(
                r.returncode, 0,
                "AC23 (d): %s must be REFUSED (non-zero exit); rc=%r stderr=%r"
                % (why, r.returncode, r.stderr[-200:]))
            self.assertEqual(
                self._dump(store), before,
                "AC23 (d): %s must write NOTHING -- the live rows changed from %r to %r"
                % (why, before, self._dump(store)))
            out = (r.stdout or "") + (r.stderr or "")
            if "NOT valid UTF-8" in why:
                self.assertTrue(
                    any(w in out.lower() for w in ("utf-8", "utf8", "decode", "encoding")),
                    "AC23 (d): %s must name the encoding error; it said %r"
                    % (why, out[-300:]))
            elif "MISSING `--content-file`" in why:
                self.assertIn(
                    "content-file", out.lower(),
                    "AC23 (d): a missing content file must be named on the output; it said %r"
                    % (out[-300:],))
    def test_update_file_flags_crlf_content_preserved(self):
        """``update --content-file`` must deliver the file's bytes EXACTLY: the
        CRLF breaks survive, no bare LF is invented and the stored row's
        character count equals the file's.  The stored content is read back
        through sqlite AND through the export-jsonl JSON document (whose
        escapes cannot be re-normalised by a text-mode read): an ABSOLUTE
        oracle, not one that travels through the file channel twice."""
        store = self.dir / "crlf" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        self._init(store)
        crlf_id = self._add(store, "audit523 crlf target row")
        lf_id = self._add(store, "audit523 lf target row")
        crlf = "audit523 crlf line one\r\nsecond line caf\u00e9 \u4e2d\u6587\r\nthird line\r\n"
        lf = "audit523 lf line one\nsecond line\n"
        for row_id, name, payload in ((crlf_id, "crlf.txt", crlf), (lf_id, "lf.txt", lf)):
            (self.dir / "crlf" / name).write_bytes(payload.encode("utf-8"))
            r = self._run(store, "update", "--id", row_id, "--content-file", str(self.dir / "crlf" / name))
            self.assertEqual(r.returncode, 0,
                             "AC23 (crlf): `update --content-file` must accept the file; rc=%r stderr=%r"
                             % (r.returncode, r.stderr[-300:]))
        rows = self._q(store, "SELECT id, content FROM memory WHERE update_of=?", (crlf_id,))
        self.assertTrue(rows, "AC23 (crlf): the file-channel update must write its replacement row")
        content = rows[0][1]
        self.assertIn("\r\n", content,
                      "AC23 (crlf): the stored row must keep the file's CRLF line breaks; it holds %r" % (content,))
        self.assertNotIn("\n", content.replace("\r\n", ""),
                         "AC23 (crlf): the stored row must hold no bare LF; it holds %r" % (content,))
        self.assertTrue(content.endswith("\r\n"),
                        "AC23 (crlf): the file's final CRLF must survive; the row ends %r" % (content[-8:],))
        self.assertEqual(len(content), len(crlf),
                         "AC23 (crlf): the stored row must have the file's character count (%d); it has %d"
                         % (len(crlf), len(content)))
        lf_rows = self._q(store, "SELECT content FROM memory WHERE update_of=?", (lf_id,))
        self.assertTrue(lf_rows, "AC23 (crlf-lf): the LF-only update must write its replacement row")
        self.assertEqual(lf_rows[0][0], lf,
                         "AC23 (crlf-lf): an LF-only file must import with LF only (no CR invented); the row holds %r"
                         % (lf_rows[0][0],))
        export = self.dir / "crlf" / "export.jsonl"
        r = self._run(store, "export-jsonl", "--out", str(export))
        self.assertEqual(r.returncode, 0,
                         "AC23 (crlf): export-jsonl must succeed; rc=%r stderr=%r"
                         % (r.returncode, r.stderr[-300:]))
        docs = [json.loads(line.decode("utf-8")) for line in export.read_bytes().split(b"\n") if line.strip()]
        doc = [d for d in docs if d.get("id") == rows[0][0]]
        self.assertTrue(doc, "AC23 (crlf): the export must carry the updated row; it carried %r"
                        % ([d.get("id") for d in docs],))
        self.assertEqual(doc[0]["content"], crlf,
                         "AC23 (crlf): the exported content must equal the file's bytes; it holds %r"
                         % (doc[0]["content"],))
    @unittest.skipIf(os.name == "nt", "the POSIX control leg runs only on non-Windows")
    def test_posix_shell_delivers_content_and_source_ref(self):
        """The offered command must also run under ``/bin/sh`` and deliver
        byte-equal content and source_ref with a hostile proof ref."""
        store = self.dir / "posix" / "store.sqlite"
        store.parent.mkdir(parents=True, exist_ok=True)
        content = "audit523 posix target content"
        none_id, entry = self._fixture(store, content, HOSTILE_PROOF_REF)
        commands = self._commands(entry)
        self.assertTrue(commands,
                        "AC23 (posix): the hygiene action must offer at least one runnable command; the entry was %r"
                        % (entry,))
        pristine = store.parent / "pristine.sqlite"
        self._copy_store(store, pristine)
        delivered = []
        for command in commands:
            self._copy_store(pristine, store)
            script = store.parent / "paste.sh"
            script.write_text(command + "\n", encoding="utf-8", newline="\n")
            r = subprocess.run(["/bin/sh", str(script)], cwd=str(store.parent), capture_output=True,
                               text=True, env=_child_env(store), timeout=300)
            row = self._updated(store, none_id)
            if r.returncode == 0 and row and row[1] == content \
                    and row[2] == HOSTILE_PROOF_REF:
                delivered.append(command)
        self.assertTrue(
            delivered,
            "AC23 (posix): no offered command ran under /bin/sh and delivered "
            "byte-equal content AND source_ref")


# Published pytest entry point (flat node id) + the direct-run entry.
def _run_cases(cases) -> None:
    """Run every (case_cls, method) pair and surface ALL failures together."""
    chunks, failures = [], 0
    for case_cls, method in cases:
        stream = io.StringIO()
        result = unittest.TextTestRunner(stream=stream, verbosity=0).run(unittest.TestSuite([case_cls(method)]))
        if not result.wasSuccessful():
            failures += 1
            chunks.append("%s.%s:\n%s" % (case_cls.__name__, method, stream.getvalue()))
    if failures:
        raise AssertionError("%d acceptance leg(s) failed on this tree:\n%s"
                             % (failures, "\n".join(chunks)))


def test_ref_channel_and_sidecar_safety():
    """AC23 (#517) pytest entry point; the spec lives on the _OperatorEdgeCase legs."""
    _run_cases([
        (_OperatorEdgeCase, "test_hostile_non_ascii_source_ref_survives_both_shells"),
        (_OperatorEdgeCase, "test_non_ascii_report_directory_survives_both_shells"),
        (_OperatorEdgeCase, "test_full_cap_content_with_crlf_survives_both_shells"),
        (_OperatorEdgeCase, "test_update_file_flags_are_exclusive_and_validated"),
        (_OperatorEdgeCase, "test_posix_shell_delivers_content_and_source_ref"),
        (_OperatorEdgeCase, "test_update_file_flags_crlf_content_preserved"),
    ])


if __name__ == "__main__":
    unittest.main()
