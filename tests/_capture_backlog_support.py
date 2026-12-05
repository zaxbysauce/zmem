"""Shared isolated, in-process CLI driver for issue #477 regressions."""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

import _store_guard  # noqa: F401

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "memory" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import storelib  # noqa: E402
from storelib import cli, write  # noqa: E402
from storelib.prepared_embedding import VectorPreparationUnavailable  # noqa: E402

CONTENT = "Station 1729 uses the violet backup circuit."
NAMESPACE = "project:backlog-477"


class BacklogCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="zmem-backlog-477-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = self.root / "store.sqlite"
        env = dict(os.environ)
        for key in ("ZMEM_REMOTE_URL", "ZMEM_STORE", "ZMEM_DATA", "CLAUDE_PLUGIN_DATA",
                    "ZCODE_PLUGIN_DATA", "ZMEM_ALLOW_REAL_STORE"):
            env.pop(key, None)
        env.update({"ZMEM_STORE": str(self.store), "ZMEM_DATA": str(self.root),
                    "HOME": str(self.root), "USERPROFILE": str(self.root),
                    "ZMEM_EMBED_PROFILE": "fake", "ZMEM_MODEL_AUTODOWNLOAD": "0",
                    "ZMEM_WRITE_EMBEDDING_WORKER": "0", "ZMEM_AUTO_REKEY": "0"})
        self.env_patch = patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.addCleanup(self._restore_environment)
        storelib._refresh_env_state()
        code, out, err = self.run_cli("init")
        self.assertEqual(code, 0, (out, err))

    def _restore_environment(self):
        self.env_patch.stop()
        storelib._refresh_env_state()

    def run_cli(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["store.py", *args]), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                cli.main()
                code = 0
            except SystemExit as exc:
                code = exc.code if isinstance(exc.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def add(self, op_id=None, content=CONTENT, mode="auto", extra=()):
        args = ["add", "--namespace", NAMESPACE, "--type", "fact", "--content", content,
                "--capture-mode", mode, "--json", *extra]
        if op_id is not None:
            args += ["--capture-op-id", str(op_id)]
        return self.run_cli(*args)

    def enqueue(self, op_id=None, content=CONTENT, extra=()):
        op_id = str(op_id or uuid.uuid4())
        with patch.object(write, "prepare_embedding", side_effect=VectorPreparationUnavailable("busy")) as prep:
            code, out, err = self.add(op_id, content, extra=extra)
        self.assertEqual(prep.call_count, 1, "failure must reach the real automatic add boundary")
        self.assertEqual(code, 0, (out, err))
        ack = json.loads(out)
        self.assertEqual(ack.get("ok"), True)
        self.assertEqual(ack.get("result"), "queued")
        self.assertEqual(ack.get("op_id"), op_id)
        self.assertNotIn("id", ack)
        return op_id

    def status(self):
        code, out, err = self.run_cli("capture-backlog", "status", "--json")
        self.assertEqual(code, 0, (out, err))
        result = json.loads(out)
        self.assertIs(result.get("ok"), True)
        return result

    def replay(self):
        return self.run_cli("capture-backlog", "replay", "--limit", "1", "--json")

    def rows(self):
        with contextlib.closing(sqlite3.connect(self.store)) as conn:
            return conn.execute("SELECT id, content, embedding_model FROM memory ORDER BY id").fetchall()
