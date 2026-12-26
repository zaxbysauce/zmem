"""Shared fixture for the issue #710 / #711 purge checks.

Every check drives the public CLI in a child process against a throwaway
store. Nothing here imports storelib into the test process.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import traceback

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"


class PurgeStore:
    """One throwaway store and the pinned environment of its children."""

    def __init__(self, root: Path):
        self.root = root
        self.store = root / "store.sqlite"
        self.ops = root / "ops"
        self.backups = root / "backups"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("ZMEM_") and key != "CLAUDE_PLUGIN_DATA"}
        self.env.update(
            ZMEM_STORE=str(self.store), ZMEM_DATA=str(root),
            ZMEM_MODELS_DIR=str(root / "no-models"),
            ZMEM_MODEL_AUTODOWNLOAD="0", ZMEM_CROSS_ENCODER="",
            ZMEM_CAPTURE_MODE="manual", PYTHONIOENCODING="utf-8")

    def _child(self, argv):
        return subprocess.run(
            [sys.executable, "-B", "-X", "utf8", *argv], env=self.env,
            capture_output=True, encoding="utf-8", timeout=120)

    def run(self, *args):
        return self._child([str(SCRIPTS / "store.py"), *args])

    def ok(self, *args):
        result = self.run(*args)
        assert result.returncode == 0, result.stderr
        return result

    def add(self, content, ns="project:x", type_="lesson"):
        return json.loads(self.ok(
            "add", "--namespace", ns, "--type", type_, "--content", content,
            "--signal", "test", "--confidence", "0.9", "--json").stdout)["id"]

    def update(self, mid, content, *extra):
        return json.loads(self.ok(
            "update", "--id", mid, "--content", content, *extra,
            "--json").stdout)["id"]

    def purge(self, *ids, extra=()):
        args = ["purge"]
        for mid in ids:
            args += ["--id", mid]
        return self.run(*args, *extra)

    def purge_with_fault(self, patch, *ids, options=""):
        """Purge with ``patch`` (source text) applied to storelib.purge."""
        code = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from storelib import purge\n" + patch + "\n"
            "sys.exit(purge.cmd_purge(ids=sys.argv[2:]%s))\n" % options)
        return self._child(["-c", code, str(SCRIPTS), *ids])

    def backup(self, name):
        """Take a real snapshot and give it a chosen, sortable name."""
        self.backups.mkdir(exist_ok=True)
        before = set(self.backups.glob("store-*.sqlite"))
        self.ok("backup", "--out-dir", str(self.backups))
        (made,) = set(self.backups.glob("store-*.sqlite")) - before
        target = self.backups / name
        made.replace(target)
        return target

    def sql(self, statement, params=(), path=None):
        with contextlib.closing(sqlite3.connect(path or self.store)) as conn:
            rows = conn.execute(statement, params).fetchall()
            conn.commit()
            return rows

    def ids(self, path=None):
        return {row[0] for row in self.sql("SELECT id FROM memory", path=path)}

    def share_evidence(self, evidence_id, excerpt, *memory_ids):
        self.sql(
            "INSERT INTO evidence (id, session_id, lane, moment, kind, ts, "
            "hash, excerpt, ref_path, ref_offset) VALUES "
            "(?, 's', 'claude', 'user_prompt', 'tool_call', "
            "'2026-09-29T00:00:00Z', ?, ?, 'x.py', 1)",
            (evidence_id, "0" * 64, excerpt))
        for mid in memory_ids:
            self.sql("INSERT INTO memory_evidence (memory_id, evidence_id) "
                     "VALUES (?, ?)", (mid, evidence_id))


def holds(path, text):
    """True when the file, or its WAL, holds ``text`` in any ASCII case."""
    needle = text.encode("utf-8").lower()
    return any(needle in part.read_bytes().lower()
               for part in (Path(path), Path(str(path) + "-wal"))
               if part.exists())


@contextlib.contextmanager
def purge_store():
    with tempfile.TemporaryDirectory(
            prefix="zmem-a12-purge-", ignore_cleanup_errors=True) as scratch:
        yield PurgeStore(Path(scratch))


def run_checks(namespace):
    """Run every module-level test_* function; return a process exit code."""
    checks = [(name, fn) for name, fn in namespace.items()
              if name.startswith("test_") and callable(fn)]
    failed = 0
    for name, fn in checks:
        try:
            fn()
        except Exception:
            failed += 1
            print("FAIL %s" % name)
            traceback.print_exc()
        else:
            print("PASS %s" % name)
    print("%d passed, %d failed" % (len(checks) - failed, failed))
    return 1 if failed or not checks else 0
