"""Acceptance checks for issue #705 (AC9-AC11) â€” the local flush drains any
queue length in 256-op chunks.

AC9/AC10 are RED at base, GREEN after the fix:
- AC9: at base `ops-flush --local` sends the whole queue as ONE apply-ops
  batch, which refuses past the 256-op limit â€” 300 writes exit 1 and stay
  waiting; after the fix the flush chunks to 256 and applies all of them.
- AC10: at base a failing apply-ops call marks nothing (the whole batch is
  lost from receipt bookkeeping); after the fix each chunk's receipts are
  marked, so a failing second chunk keeps the first chunk's receipts and
  leaves only the rest waiting.
AC11 is PRESERVING: GREEN at base and at head â€” 256 writes or fewer behave
exactly as before.

Runs under pytest and standalone (CI convention):
``python -X utf8 -m pytest -q tests/test_a42_local_flush.py`` or
``python tests/test_a42_local_flush.py``.
"""
import _store_guard  # noqa: F401  (issue #244 isolation guard)

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
STORE_PY = SCRIPTS_DIR / "store.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

_PIN_KEYS = (
    "ZMEM_HOME", "ZMEM_STORE", "ZMEM_DATA", "ZMEM_MODELS_DIR",
    "ZMEM_MODEL_AUTODOWNLOAD", "PYTHONIOENCODING", "ZMEM_INJECT",
    "ZMEM_MCP_TOKEN", "ZMEM_MCP_TOKEN_FILE", "ZMEM_MCP_TOKENS_FILE",
    "ZMEM_MCP_URL", "ZMEM_REMOTE_URL",
)


class LocalFlushBase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="zmem-a42-flush-")
        self._saved = {k: os.environ.get(k) for k in _PIN_KEYS}
        for k in _PIN_KEYS:
            os.environ.pop(k, None)
        os.environ.update({
            "ZMEM_HOME": str(REPO_ROOT),
            "ZMEM_STORE": os.path.join(self._tmp, "store.sqlite"),
            "ZMEM_DATA": self._tmp,
            "ZMEM_MODELS_DIR": os.path.join(self._tmp, "missing-models"),
            "ZMEM_MODEL_AUTODOWNLOAD": "0",
            "PYTHONIOENCODING": "utf-8",
        })
        self.env = dict(os.environ)
        from fleet import opqueue
        self.opqueue = opqueue

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _enqueue(self, count, tag="a42"):
        ids = []
        for i in range(count):
            entry = self.opqueue.enqueue(
                "local", "capture",
                {"content": f"{tag} backlog probe {i}", "type": "fact",
                 "namespace": "user:global", "capture_mode": "auto",
                 "signal": "user", "confidence": 0.5,
                 "source_ref": "session:a42probe"},
                env=self.env)
            ids.append(entry["op_id"])
        return ids

    def _flush_cli(self):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY),
             "ops-flush", "--local", "--json"],
            capture_output=True, text=True, cwd=str(SCRIPTS_DIR),
            timeout=300, env=self.env)

    def _store_rows(self, tag):
        import sqlite3
        store = os.environ["ZMEM_STORE"]
        conn = sqlite3.connect(store)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM memory WHERE content LIKE ?",
                (f"{tag} backlog probe%",)).fetchone()[0]
        finally:
            conn.close()

    def _pending_ids(self):
        return [e["op_id"] for e in self.opqueue.pending("local", self.env)]


class MoreThanOneBatchTest(LocalFlushBase):
    """AC9 (issue #705): 300 waiting writes all apply in one local flush.
    RED at base, GREEN after the fix."""

    def test_more_than_one_batch(self):
        tag = "a42 ac9"
        self._enqueue(300, tag=tag)
        self.assertEqual(len(self._pending_ids()), 300)
        r = self._flush_cli()
        if r.returncode != 0:
            self.fail(
                "local flush failed past the 256-op limit "
                f"(exit {r.returncode}; stderr={r.stderr.strip()[:160]!r}; "
                f"still waiting={len(self._pending_ids())}; AC9 requires all "
                "300 writes to apply in one ops-flush --local)")
        self.assertEqual(len(self._pending_ids()), 0,
                         "AC9: the queue must drain completely")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out.get("count"), 300, out)
        self.assertEqual(len(out.get("receipts") or []), 300, out)
        # PC-8: the writes must be REALLY applied — committed receipts for
        # fresh unique writes and the rows present in the real store.
        statuses = {rc.get("status") for rc in out.get("receipts") or []}
        self.assertEqual(statuses, {"committed"},
                         f"AC9: every receipt must be committed: {statuses}")
        self.assertEqual(self._store_rows(tag), 300,
                         "AC9: the 300 writes must exist in the store")


class PartialFailureTest(LocalFlushBase):
    """AC10 (issue #705): a failing second chunk keeps the first chunk's
    receipts and leaves only the rest waiting."""

    def _fake_chunked_run(self, scenario):
        """A subprocess.run stand-in shaped by CALL INDEX (the fixed CLI
        chunks to 256 ops): call 1 returns 256 committed receipts; call 2
        injects the CURRENT limb's failure (``timeout`` raises
        TimeoutExpired, ``malformed`` returns exit 0 with unparseable
        stdout). The >256-op guard runs FIRST so a base (non-chunking)
        whole-batch call still fails like the real apply-ops boundary."""
        def fake_run(argv, **kw):
            payload_lines = str(kw.get("input", "")).splitlines()
            if len(payload_lines) > 256:
                return mock.Mock(
                    returncode=2, stdout="",
                    stderr="[zmem] apply-ops: batch exceeds the 256-op limit")
            fake_run.calls = getattr(fake_run, "calls", 0) + 1
            payload_ids = [json.loads(l).get("op_id")
                           for l in payload_lines]
            if fake_run.calls == 1:
                receipts = [{"op_id": oid, "op": "capture",
                             "status": "committed"} for oid in payload_ids]
                out = io.StringIO(json.dumps(
                    {"ok": True, "count": len(receipts),
                     "receipts": receipts}) + "\n")
                return mock.Mock(returncode=0,
                                 stdout=out.getvalue(), stderr="")
            if scenario == "timeout":
                raise subprocess.TimeoutExpired("apply-ops", 120)
            return mock.Mock(returncode=0, stdout="not-json-at-all",
                             stderr="")
        return fake_run

    def _reset_queue(self):
        """Drop the queue + expired journal so each injected-failure limb
        starts from a fresh 300-op backlog (the returncode-1 leg's state
        must not contaminate the later limbs' counts; the per-queue lock
        sidecar is never deleted by design and reads nothing)."""
        queue_file = self.opqueue.queue_path("local", self.env)
        queue_file.unlink(missing_ok=True)
        queue_file.with_name(queue_file.name.replace(
            ".jsonl", ".expired.jsonl")).unlink(missing_ok=True)

    def _committed_among(self, ids):
        """Committed statuses among THIS limb's op_ids (later legs share
        the queue with earlier legs' terminal history)."""
        entries = self.opqueue._read_entries(
            self.opqueue.queue_path("local", self.env))
        wanted = set(ids)
        return {e["op_id"] for e in entries
                if e.get("status") == "committed" and e["op_id"] in wanted}

    def test_partial_failure(self):
        ids = self._enqueue(300)
        from storelib import cli as cli_mod

        def fake_run(argv, **kw):
            # Behave like the REAL apply-ops boundary: a payload over the
            # 256-op limit is refused outright (the authentic base failure);
            # a within-limit chunk gets receipts; the SECOND chunk call is
            # injected a subprocess failure.
            payload_lines = str(kw.get("input", "")).splitlines()
            if len(payload_lines) > 256:
                return mock.Mock(
                    returncode=2, stdout="",
                    stderr="[zmem] apply-ops: batch exceeds the 256-op limit")
            if not hasattr(fake_run, "calls"):
                fake_run.calls = 0
            fake_run.calls += 1
            payload_ids = [json.loads(l).get("op_id")
                           for l in payload_lines]
            if fake_run.calls == 1:
                receipts = [{"op_id": oid, "op": "capture",
                             "status": "committed"} for oid in payload_ids]
                out = io.StringIO(json.dumps(
                    {"ok": True, "count": len(receipts),
                     "receipts": receipts}) + "\n")
                return mock.Mock(returncode=0,
                                 stdout=out.getvalue(), stderr="")
            return mock.Mock(returncode=1, stdout="",
                             stderr="[zmem] apply-ops: injected chunk failure")

        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with mock.patch("subprocess.run", side_effect=None) as patched:
                patched.side_effect = fake_run
                rc = cli_mod._cmd_ops_flush(None, mock.Mock(local=True))
        if len(self._pending_ids()) != 44:
            self.fail(
                "chunk failure lost all receipts "
                f"(still waiting={len(self._pending_ids())}; AC10 requires "
                "the first chunk's receipts marked (256 committed) and only "
                "the remaining 44 left waiting)")
        self.assertEqual(rc, 1, "a failing chunk must exit non-zero")
        entries = self.opqueue._read_entries(
            self.opqueue.queue_path("local", self.env))
        committed = {e["op_id"] for e in entries
                     if e.get("status") == "committed"}
        self.assertEqual(len(committed), 256,
                         "the first chunk's receipts must be marked")

        # PC-10 limb (a) — TIMEOUT: the second chunk's subprocess call
        # raises TimeoutExpired. The CLI must treat it as a chunk failure
        # (exit 1) with the FIRST chunk's 256 receipts marked and only the
        # remaining 44 waiting.
        self._reset_queue()
        timeout_ids = self._enqueue(300)
        self.assertEqual(len(self._pending_ids()), 300, timeout_ids)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with mock.patch("subprocess.run", side_effect=None) as patched:
                patched.side_effect = self._fake_chunked_run("timeout")
                rc = cli_mod._cmd_ops_flush(None, mock.Mock(local=True))
        if len(self._pending_ids()) != 44:
            self.fail(
                "TIMEOUT limb lost the first chunk's receipts "
                f"(still waiting={len(self._pending_ids())}; AC10/PC-10 "
                "requires a TimeoutExpired second chunk to keep the first "
                "chunk's 256 receipts marked and leave only 44 waiting)")
        self.assertEqual(rc, 1, "a timed-out chunk must exit non-zero")
        self.assertEqual(len(self._committed_among(timeout_ids)), 256,
                         "TIMEOUT limb: the first chunk's receipts must be "
                         "marked before the failure")

        # PC-10 limb (b) — MALFORMED: the second chunk exits 0 but its
        # stdout is not JSON. Unparseable output IS a chunk failure: exit
        # 1, first chunk's 256 receipts marked, the rest waiting.
        self._reset_queue()
        malformed_ids = self._enqueue(300)
        self.assertEqual(len(self._pending_ids()), 300, malformed_ids)
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with mock.patch("subprocess.run", side_effect=None) as patched:
                patched.side_effect = self._fake_chunked_run("malformed")
                rc = cli_mod._cmd_ops_flush(None, mock.Mock(local=True))
        if len(self._pending_ids()) != 44:
            self.fail(
                "MALFORMED limb lost the first chunk's receipts "
                f"(still waiting={len(self._pending_ids())}; AC10/PC-10 "
                "requires unparseable second-chunk output to be a chunk "
                "failure that keeps the first chunk's 256 receipts marked "
                "and leaves only 44 waiting)")
        self.assertEqual(rc, 1, "malformed chunk output must exit non-zero")
        self.assertEqual(len(self._committed_among(malformed_ids)), 256,
                         "MALFORMED limb: the first chunk's receipts must "
                         "be marked before the failure")


class UnstorableTextTest(LocalFlushBase):
    """Issue #768: an op that SQLite cannot store becomes terminal, and the
    chunks after it are flushed."""

    def _flush_in_chunks_of_two(self):
        from storelib import cli as cli_mod
        out = io.StringIO()
        with (redirect_stdout(out), redirect_stderr(io.StringIO()),
              mock.patch.object(self.opqueue, "FLUSH_CHUNK", 2)):
            rc = cli_mod._cmd_ops_flush(None, mock.Mock(local=True))
        return rc, json.loads(out.getvalue())

    def _check(self, bad_op_id, tag):
        rc, out = self._flush_in_chunks_of_two()
        self.assertEqual(self._pending_ids(), [], out)
        self.assertEqual((rc, out["ok"], out["count"]), (0, True, 4), out)
        entries = {e["op_id"]: e for e in self.opqueue._read_entries(
            self.opqueue.queue_path("local", self.env))}
        refused = entries.pop(bad_op_id)
        self.assertEqual(refused["status"], "rejected")
        self.assertEqual(refused["receipt"]["error"], "bad_op")
        self.assertEqual({e["status"] for e in entries.values()}, {"committed"})
        self.assertEqual(self._store_rows(tag), 3)

    def test_unstorable_target_does_not_block_later_chunks(self):
        bad = self.opqueue.enqueue(
            "local", "supersede", {"id_or_dep": "\ud800", "reason": "probe"},
            env=self.env)
        self._enqueue(3, tag="a42 target")
        self._check(bad["op_id"], "a42 target")

    def test_unstorable_op_id_does_not_block_later_chunks(self):
        first = self._enqueue(4, tag="a42 op-id")[0]
        path = self.opqueue.queue_path("local", self.env)
        path.write_text(path.read_text(encoding="utf-8").replace(
            json.dumps(first), json.dumps("\ud800")), encoding="utf-8")
        self._check("\ud800", "a42 op-id")

    def test_ops_enqueue_refuses_unstorable_text(self):
        for args_json in ('{"id_or_dep": "\\ud800", "reason": "probe"}',
                          '{"id_or_dep": "x", "reason": "a \\ud83d cut"}',
                          '{"id_or_dep": "x", "confidence": NaN}'):
            r = subprocess.run(
                [sys.executable, "-X", "utf8", str(STORE_PY), "ops-enqueue",
                 "--op", "supersede", "--args", args_json, "--json"],
                capture_output=True, text=True, encoding="utf-8",
                cwd=str(SCRIPTS_DIR), timeout=120, env=self.env)
            self.assertEqual((r.returncode, r.stdout), (2, ""), args_json)
            self.assertIn("nothing was queued", r.stderr)
            self.assertEqual(self._pending_ids(), [])


class LargeQueueTest(LocalFlushBase):
    """Issue #768 criterion 5: apply-ops refuses an input above its byte
    limit, so the flush splits the queue by size too."""

    def test_a_chunk_above_the_size_limit_is_flushed(self):
        from storelib import cli as cli_mod
        tag = "a42 size"
        # Seven characters of six bytes each in a JSON line, and one space.
        body = (7 * chr(0xE9) + " ") * 7500
        for i in range(14):
            self.opqueue.enqueue(
                "local", "add",
                {"content": f"{tag} backlog probe {i} {body}", "type": "fact",
                 "namespace": "user:global"}, env=self.env)
        queued = self.opqueue.queue_path("local", self.env).stat().st_size
        self.assertGreater(queued, cli_mod.APPLY_OPS_MAX_INPUT_BYTES)
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual(self._pending_ids(), [])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual((out["ok"], out["count"]), (True, 14))
        self.assertEqual({rc["status"] for rc in out["receipts"]}, {"committed"})
        self.assertEqual(self._store_rows(tag), 14)

    def test_a_write_above_the_size_limit_is_refused_alone(self):
        from storelib import cli as cli_mod
        tag = "a42 oversize"
        ids = self._enqueue(3, tag=tag)
        path = self.opqueue.queue_path("local", self.env)
        path.write_text(path.read_text(encoding="utf-8").replace(
            f"{tag} backlog probe 1",
            "x" * cli_mod.APPLY_OPS_MAX_INPUT_BYTES), encoding="utf-8")
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        receipts = {rc["op_id"]: rc for rc in out["receipts"]}
        self.assertEqual((out["ok"], sorted(receipts)), (True, sorted(ids)))
        self.assertEqual((receipts[ids[1]]["status"], receipts[ids[1]]["error"]),
                         ("rejected", "operation_too_large"))
        self.assertEqual(self._pending_ids(), [])
        entries = {e["op_id"]: e for e in self.opqueue._read_entries(path)}
        self.assertEqual([entries[i]["status"] for i in ids],
                         ["committed", "rejected", "committed"])
        # The reason stays when the queue moves the record to its archive.
        self.assertEqual(self.opqueue.refusal_metadata(entries[ids[1]]),
                         {"op": "capture", "error": "operation_too_large"})
        self.assertEqual(self._store_rows(tag), 2)

    def test_no_chunk_passes_either_limit(self):
        from storelib import cli as cli_mod
        ids = self._enqueue(12)
        path = self.opqueue.queue_path("local", self.env)
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines()]
        for i, row in enumerate(rows):  # lines of different lengths
            row["args"]["content"] += "y" * (37 * i % 101)
        queue = "".join(json.dumps(row) + "\n" for row in rows)
        longest = max(len(json.dumps({k: row[k] for k in ("op_id", "op", "args")}))
                      for row in rows)
        sent, sizes = [], []

        def fake_run(_argv, **kw):
            # A text pipe writes a CRLF for each newline on Windows.
            sizes.append(len(kw["input"].replace("\n", "\r\n").encode("utf-8")))
            sent.append([json.loads(line)["op_id"]
                         for line in kw["input"].split("\n")])
            return mock.Mock(returncode=0, stderr="", stdout=json.dumps(
                {"ok": True, "receipts": [{"op_id": op_id, "status": "committed"}
                                          for op_id in sent[-1]]}))

        for limit in range(longest, 3 * longest, 7):
            path.write_text(queue, encoding="utf-8")
            sent.clear()
            sizes.clear()
            with (redirect_stdout(io.StringIO()),
                  mock.patch.object(cli_mod, "APPLY_OPS_MAX_INPUT_BYTES", limit),
                  mock.patch.object(self.opqueue, "FLUSH_CHUNK", 3),
                  mock.patch("subprocess.run", fake_run)):
                rc = cli_mod._cmd_ops_flush(None, mock.Mock(local=True))
            self.assertEqual(rc, 0)
            self.assertEqual([op_id for chunk in sent for op_id in chunk], ids)
            self.assertLessEqual(max(map(len, sent)), 3)
            self.assertLessEqual(max(sizes), limit)
            self.assertEqual(self._pending_ids(), [])


class DependencyTest(LocalFlushBase):
    """Issue #772 items 62 and 70: an operation that names another one."""

    def _queue(self, op, args, depends_on=None):
        return self.opqueue.enqueue("local", op, args, depends_on=depends_on,
                                    env=self.env)["op_id"]

    def _flushed(self):
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        out = json.loads(r.stdout.strip().splitlines()[-1])
        return {rc["op_id"]: (rc["status"], rc.get("error"))
                for rc in out["receipts"]}

    def test_a_dependency_over_a_chunk_border_works(self):
        tag = "a42 chunks"
        fact = {"type": "fact", "namespace": "user:global"}
        old, gone = [self._queue("add", {**fact, "content": f"{tag} {word}"})
                     for word in ("parent amber", "second cobalt")]
        self._enqueue(254, tag=tag)  # the first chunk is full
        new = self._queue("update", {
            "id_or_dep": old, "content": f"{tag} parent corrected"}, old)
        end = self._queue("supersede", {"id_or_dep": gone, "reason": "obsolete"})
        got = self._flushed()
        self.assertEqual([got[op_id] for op_id in (old, gone, new, end)],
                         [("committed", None)] * 4)
        # A later flush finds the operation too.
        last = self._queue("invalidate", {"id_or_dep": new, "reason": "wrong"}, new)
        self.assertEqual(self._flushed(), {last: ("committed", None)})
        # A delivered operation stays in the queue file, so its ID is known.
        other = self._queue("add", {**fact, "content": f"{tag} third walnut"})
        self._flushed()
        only_target = self._queue("supersede", {"id_or_dep": other, "reason": "old"})
        self.assertEqual(self._flushed(), {only_target: ("committed", None)})
        self.assertEqual(self._pending_ids(), [])

    def test_only_a_known_operation_id_stays_in_the_queue(self):
        parent = self._queue("add", {"type": "fact", "namespace": "user:global",
                                     "content": "a42 parent"})
        earlier, unknown = "0123456789abcdef" * 2, "fedcba9876543210" * 2
        for key in ("id_or_dep", "id"):
            for target, depends_on, kept in (
                    (parent, None, True), (earlier, earlier, True),
                    (unknown, None, False), (unknown, earlier, False)):
                with self.subTest(key=key, kept=kept, depends_on=depends_on):
                    self._queue("supersede", {key: target, "reason": target},
                                depends_on)
                    args = self.opqueue.pending("local", self.env)[-1]["args"]
                    self.assertEqual(args[key] == target, kept, args)
                    self.assertNotIn(target, args["reason"])

    def _damage(self, damaged):
        """Give these queued operations a dependency that no client can write."""
        path = self.opqueue.queue_path("local", self.env)
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            if row["op_id"] in damaged:
                row["depends_on"] = damaged[row["op_id"]]
        path.write_text("".join(json.dumps(row) + "\n" for row in rows),
                        encoding="utf-8")

    def _queue_damaged(self, tag):
        fact = {"type": "fact", "namespace": "user:global"}
        damaged = {self._queue("add", {**fact, "content": f"{tag} backlog probe {word}"}): value
                   for word, value in (("amber", 5), ("cobalt", ""), ("walnut", ["x"]),
                                       ("granite", "\ud800"))}
        child = self._queue("add", {**fact, "content": f"{tag} backlog probe of a child"},
                            next(iter(damaged)))
        good = self._queue("add", {**fact, "content": f"{tag} backlog probe, healthy"})
        self._damage(damaged)
        return damaged, child, good

    def test_a_damaged_dependency_is_refused_alone(self):
        damaged, child, good = self._queue_damaged("a42 damaged")
        self.assertEqual(self._flushed(), {
            **{op_id: ("rejected", "invalid_operation") for op_id in damaged},
            child: ("blocked", "dependency_not_committed"),
            good: ("committed", None)})
        self.assertEqual(self._store_rows("a42 damaged"), 1)
        self.assertEqual(self._pending_ids(), [])

    def test_a_remote_flush_refuses_a_damaged_dependency_too(self):
        damaged, child, good = self._queue_damaged("a42 remote")
        sent = []

        class _AnyHub:
            def apply_ops(self, ops, principal="", deadline_ms=None):
                sent.extend(op["op_id"] for op in ops)
                return {"ok": True, "receipts": [
                    {"op_id": op["op_id"], "status": "committed"} for op in ops]}

        self.opqueue.flush("local", _AnyHub(), self.env)
        self.assertEqual(sent, [good])
        path = self.opqueue.queue_path("local", self.env)
        self.assertEqual(
            {e["op_id"]: e["receipt"].get("error")
             for e in self.opqueue._read_entries(path)},
            {**dict.fromkeys(damaged, "invalid_operation"),
             child: "dependency_not_committed", good: None})

    def test_an_operation_waits_for_its_dependency(self):
        tag = "a42 depends"
        bad = self._queue("add", {"type": "no-such-type", "content": "x",
                                  "namespace": "user:global"})
        child = self._queue("add", {
            "type": "fact", "namespace": "user:global",
            "content": f"{tag} backlog probe of a refused parent"}, bad)
        self.assertEqual(self._flushed(), {
            bad: ("rejected", "invalid_type"),
            child: ("blocked", "dependency_not_committed")})
        self.assertEqual(self._store_rows(tag), 0)


class RemoteHubBase(LocalFlushBase):
    """A hub with a ledger and with both size limits of a real one."""

    LIMIT = 4 * 1024 * 1024

    def setUp(self):
        super().setUp()
        self.applied = set()  # the ledger of the hub
        self.answers = {}     # op ID -> error that the hub gives
        self.down_at = None   # number of the request that fails

    def _resize(self, op_ids, size, char="x"):
        """Make the queued texts of these operations longer."""
        path = self.opqueue.queue_path("local", self.env)
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines()]
        for row in rows:
            if row["op_id"] in op_ids:
                row["args"]["content"] += char * size
        path.write_text("".join(json.dumps(row) + "\n" for row in rows),
                        encoding="utf-8")

    def _flush(self):
        """Flush to a hub with both limits of a real one; return the sent IDs."""
        from storelib import cli as cli_mod
        self.assertEqual(cli_mod.APPLY_OPS_MAX_INPUT_BYTES, self.LIMIT)
        sent, test = [], self

        class _Hub:
            def apply_ops(self, ops, principal="", deadline_ms=None):
                request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "apply_ops", "arguments": {
                               "ops": ops, "principal": principal,
                               "client_protocol": 1, "deadline_ms": 60000}}}
                body = len(json.dumps(request, ensure_ascii=False,
                                      separators=(",", ":")).encode("utf-8"))
                # The hub sends one line for each op to apply-ops.
                lines = sum(len(json.dumps(op, ensure_ascii=False).encode("utf-8"))
                            + len("\r\n") for op in ops)
                sent.append([op["op_id"] for op in ops])
                if max(body, lines) > test.LIMIT or len(sent) == test.down_at:
                    return {"ok": False, "reason": "hub-unreachable"}
                return {"ok": True, "receipts": [self._apply(op) for op in ops]}

            def _apply(self, op):
                if op["depends_on"] and op["depends_on"] not in test.applied:
                    return {"op_id": op["op_id"], "status": "blocked",
                            "error": "dependency_not_committed"}
                if op["op_id"] in test.answers:
                    return {"op_id": op["op_id"], "status": "rejected",
                            "error": test.answers[op["op_id"]]}
                test.applied.add(op["op_id"])
                return {"op_id": op["op_id"], "status": "committed"}

        result = self.opqueue.flush("local", _Hub(), self.env)
        return sent, result

    def _statuses(self):
        path = self.opqueue.queue_path("local", self.env)
        return [(e["status"], (e.get("receipt") or {}).get("error"))
                for e in self.opqueue._read_entries(path)]


class RemoteSizeTest(RemoteHubBase):
    """Issue #772 item 61: the hub refuses a request above 4 MiB."""

    def test_a_queue_above_the_limit_is_sent_in_parts(self):
        ids = self._enqueue(240)
        # The flush also rewrites the type of these old captures.
        path = self.opqueue.queue_path("local", self.env)
        path.write_text(path.read_text(encoding="utf-8").replace(
            '"type": "fact"', '"type": "positive"'), encoding="utf-8")
        self._resize(ids, 50_000)
        sent, result = self._flush()
        self.assertTrue(result["ok"], [len(part) for part in sent])
        self.assertEqual([op_id for part in sent for op_id in part], ids)
        self.assertEqual(len(sent), 3)
        self.assertEqual(self._pending_ids(), [])

    def test_a_write_above_the_limit_is_refused_alone(self):
        ids = self._enqueue(3)
        child = self.opqueue.enqueue(
            "local", "update", {"id_or_dep": ids[1], "content": "a child"},
            depends_on=ids[1], env=self.env)["op_id"]
        self._resize(ids[1:2], self.LIMIT)
        sent, result = self._flush()
        self.assertTrue(result["ok"])
        self.assertEqual(sent, [[ids[0], ids[2]]])
        self.assertNotIn(child, sent[0])
        self.assertEqual(self._statuses(), [
            ("committed", None), ("rejected", "operation_too_large"),
            ("committed", None), ("blocked", "dependency_not_committed")])

    def test_the_size_is_counted_as_the_hub_gets_it(self):
        ids = self._enqueue(1)
        # 3 MB in the request, and 9 MB in the queue file with its escapes.
        self._resize(ids, 1_500_000, chr(0xE9))
        sent, result = self._flush()
        self.assertEqual((result["ok"], sent), (True, [ids]))
        self.assertEqual(self._pending_ids(), [])

    def _body_size(self, op):
        """The bytes of a request with only this operation."""
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                   "params": {"name": "apply_ops", "arguments": {
                       "ops": [{k: op.get(k) for k in (
                           "op_id", "op", "args", "depends_on", "client_seq")}],
                       "principal": "", "client_protocol": 1,
                       "deadline_ms": 60000}}}
        return len(json.dumps(request, ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8"))

    def _flush_one_of_size(self, size, change=lambda args: None):
        """Queue an operation of this size and a small one, and flush them."""
        path = self.opqueue.queue_path("local", self.env)
        path.unlink(missing_ok=True)
        ids = self._enqueue(2)
        rows = [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines()]
        change(rows[0]["args"])
        rows[0]["args"]["content"] += "x" * (size - self._body_size(rows[0]))
        self.assertEqual(self._body_size(rows[0]), size)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows),
                        encoding="utf-8")
        sent, result = self._flush()
        self.assertTrue(result["ok"], [len(part) for part in sent])
        self.assertEqual(self._pending_ids(), [])
        status, other = self._statuses()
        self.assertEqual(other, ("committed", None))
        return ids, sent, status

    def test_an_operation_that_fits_alone_is_sent_alone(self):
        """Issue #772 item 94."""
        for room in (16 * 1024, 64):
            ids, sent, status = self._flush_one_of_size(self.LIMIT - room)
            self.assertEqual((sent, status),
                             ([ids[:1], ids[1:]], ("committed", None)), room)

    def test_an_operation_that_the_hub_refuses_is_not_sent(self):
        """Issue #772 item 94: one sent anyway would stop each later flush."""
        def many_parts(args):
            args["parts"] = [0] * 2000  # the line for apply-ops has more spaces

        def old_capture(args):
            args["type"] = "guardrail"  # the flush adds a tag to it

        for size, change in ((self.LIMIT + 1, lambda args: None),
                             (self.LIMIT - 64, many_parts),
                             (self.LIMIT - 8, old_capture)):
            ids, sent, status = self._flush_one_of_size(size, change)
            self.assertEqual((sent, status), (
                [ids[1:]], ("rejected", "operation_too_large")), change)

    def test_the_counted_request_is_the_one_that_the_client_sends(self):
        from fleet import transport
        calls = []

        async def call(_url, _token, tool, arguments):
            calls.append({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                          "params": {"name": tool, "arguments": arguments}})
            return {"ok": True, "receipts": []}

        http = transport.McpHttp(
            url="http://hub.invalid/mcp", token="t", call_fn=call,
            executor=transport.DeadlineExecutor(), deadline_s=7.0)
        self._enqueue(1)
        [entry] = self.opqueue.pending("local", self.env)
        self.opqueue.flush("local", http, self.env)
        sent = len(json.dumps(calls[0], ensure_ascii=False,
                              separators=(",", ":")).encode("utf-8"))
        for limit, refused in ((sent + 8, False), (sent - 1, True)):
            with (mock.patch.object(self.opqueue, "REQUEST_MAX_BYTES", limit),
                  mock.patch.object(self.opqueue, "FLUSH_MAX_BYTES", 1)):
                self.assertIs(self.opqueue._too_large(entry, self.env), refused)

    def test_a_large_parent_does_not_stop_its_retried_child(self):
        [parent] = self._enqueue(1)
        child = self.opqueue.enqueue(
            "local", "update", {"id_or_dep": parent, "content": "a child"},
            depends_on=parent, env=self.env)["op_id"]
        self.opqueue.mark_receipts("local", [
            {"op_id": parent, "status": "committed"},
            {"op_id": child, "status": "rejected",
             "error": "vector_preparation_retry"}], self.env)
        self.applied.add(parent)
        [other] = self._enqueue(1)
        self._resize([parent, child], 2_500_000)
        sent, result = self._flush()
        # The hub knows the parent from its ledger, so the child goes alone.
        self.assertEqual((result["ok"], sent), (True, [[child, other]]))
        self.assertEqual(self._pending_ids(), [])

    def _large_waiting_pair(self):
        """A parent that waits for a vector, its child, and another operation.
        The parent and the child do not fit in one request."""
        [parent] = self._enqueue(1)
        child = self.opqueue.enqueue(
            "local", "update", {"id_or_dep": parent, "content": "a child"},
            depends_on=parent, env=self.env)["op_id"]
        [other] = self._enqueue(1)
        self._resize([parent, child], 2_500_000)
        self.answers[parent] = "vector_preparation_retry"
        sent, _ = self._flush()
        self.assertEqual(sent, [[parent], [child, other]])
        return parent, child, other

    def test_a_child_waits_when_its_large_parent_waits(self):
        parent, child, _other = self._large_waiting_pair()
        # The child goes alone while its parent is pending. Both stay in the
        # queue, and the other operation is delivered.
        waiting = [("pending", "vector_preparation_retry"),
                   ("pending", "dependency_not_committed"), ("committed", None)]
        self.assertEqual(self._statuses(), waiting)
        sent, _ = self._flush()
        self.assertEqual(sent, [[parent], [child]])
        self.assertEqual(self._statuses(), waiting)
        self.answers.clear()
        sent, _ = self._flush()
        self.assertEqual(sent, [[parent], [child]])
        self.assertEqual(self._statuses(), [("committed", None)] * 3)

    def test_a_refused_parent_does_not_stall_the_queue(self):
        parent, child, _other = self._large_waiting_pair()
        # The hub refuses the parent for good, and is down for the child.
        self.answers[parent], self.down_at = "namespace_not_allowed", 2
        sent, _ = self._flush()
        self.assertEqual(sent, [[parent], [child]])
        self.assertEqual(self._pending_ids(), [child])
        [late] = self._enqueue(1)
        self.down_at = None
        sent, result = self._flush()
        self.assertEqual((result["ok"], sent), (True, [[child, late]]))
        self.assertEqual(self._statuses(), [
            ("rejected", "namespace_not_allowed"),
            ("blocked", "dependency_not_committed"),
            ("committed", None), ("committed", None)])


class RefusedBeforeTheQueueTest(LocalFlushBase):
    """Issue #772 item 66: a write that can never be sent is not queued."""

    LARGE = 4 * 1024 * 1024 + 1

    def _args(self, size):
        return {"type": "fact", "namespace": "user:global",
                "content": "a42 " + "word " * (size // 5)}

    def _queue_bytes(self):
        path = self.opqueue.queue_path("local", self.env)
        return path.read_bytes() if path.exists() else b""

    def test_a_write_that_is_too_large_is_not_queued(self):
        self._enqueue(1)
        before = self._queue_bytes()
        for _repeat in range(2):
            entry = self.opqueue.enqueue("local", "add", self._args(self.LARGE),
                                         env=self.env, dedup_key="a" * 64)
            self.assertEqual((entry["status"], entry.get("error")),
                             ("rejected", "operation_too_large"))
        self.assertEqual(self._queue_bytes(), before)
        entry = self.opqueue.enqueue("local", "add", self._args(1_000_000),
                                     env=self.env, dedup_key="a" * 64)
        self.assertEqual(entry["status"], "pending")

    def test_ops_enqueue_says_that_the_write_is_too_large(self):
        import argparse
        from storelib import cli as cli_mod
        out, err = io.StringIO(), io.StringIO()
        # No shell can give an argument of this size.
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_mod._cmd_ops_enqueue(argparse.Namespace(
                principal=None, op="add", dedup_key=None, depends_on=None,
                args_json=json.dumps(self._args(self.LARGE)), json=True))
        self.assertEqual((code, out.getvalue()), (2, ""))
        self.assertIn("too large", err.getvalue())
        self.assertIn("nothing was queued", err.getvalue())
        self.assertNotIn("namespace", err.getvalue())
        self.assertEqual(self._queue_bytes(), b"")

    def test_a_remote_add_says_that_the_write_is_too_large(self):
        env = dict(self.env, ZMEM_REMOTE_URL="http://127.0.0.1:9/mcp")
        del env["ZMEM_STORE"]
        r = subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY), "add", "--type", "fact",
             "--namespace", "user:global", "--content", "-"],
            input=self._args(self.LARGE)["content"], capture_output=True,
            text=True, encoding="utf-8", cwd=str(SCRIPTS_DIR), timeout=120, env=env)
        self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr[-400:])
        self.assertIn("too large", r.stderr)
        self.assertNotIn("namespace", r.stderr)
        self.assertEqual(self.opqueue.pending("local", env), [])


class DependsOnOptionTest(RemoteHubBase):
    """Issue #772 item 84: ``ops-enqueue --depends-on``."""

    def _cli(self, op, args, depends_on=None):
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(STORE_PY), "ops-enqueue",
             "--op", op, "--args", json.dumps(args), "--json",
             *([] if depends_on is None else ["--depends-on", depends_on])],
            capture_output=True, text=True, encoding="utf-8",
            cwd=str(SCRIPTS_DIR), timeout=120, env=self.env)

    def _queue_cli(self, op, args, depends_on=None):
        r = self._cli(op, args, depends_on)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        return json.loads(r.stdout)["op_id"]

    def _add(self, text, depends_on=None, kind="fact"):
        return self._queue_cli("add", {
            "type": kind, "namespace": "user:global", "content": text}, depends_on)

    def test_a_child_waits_while_its_parent_is_tried_again(self):
        parent = self._add("a42 parent amber")
        child = self._queue_cli("update", {
            "id_or_dep": parent, "content": "a42 parent corrected"}, parent)
        self.answers[parent] = "vector_preparation_retry"
        self._flush()
        self.assertEqual(self._pending_ids(), [parent, child])
        self.answers.clear()
        sent, _ = self._flush()
        self.assertEqual(sent, [[parent, child]])
        self.assertEqual(self._statuses(), [("committed", None)] * 2)

    def test_each_kind_of_dependency(self):
        from storelib import cli as cli_mod
        applied = self._add("a42 applied amber")
        refused = self._add("a42 refused cobalt", kind="no-such-type")
        self.assertEqual(self._flush_cli().returncode, 0)
        parent = self._add("a42 parent walnut")
        blocked = ("blocked", "dependency_not_committed")
        want = {
            self._add("a42 first granite", applied): ("committed", None),
            self._add("a42 second copper", parent): ("committed", None),
            self._add("a42 third velvet", refused): blocked,
            self._add("a42 fourth marble", "0123456789abcdef" * 2): blocked,
            self._add("a42 fifth saffron"): ("committed", None)}
        out = io.StringIO()
        with (redirect_stdout(out),
              mock.patch.object(self.opqueue, "FLUSH_CHUNK", 1)):
            self.assertEqual(
                cli_mod._cmd_ops_flush(None, mock.Mock(local=True)), 0)
        got = {rc["op_id"]: (rc["status"], rc.get("error"))
               for rc in json.loads(out.getvalue())["receipts"]}
        self.assertEqual(got.pop(parent), ("committed", None))
        self.assertEqual(got, want)
        self.assertEqual(self._pending_ids(), [])

    def test_a_child_ends_when_its_parent_went_to_a_hub(self):
        """Item 88: the local store does not know the parent."""
        parent = self._add("a42 parent amber")
        self._flush()
        self._add("a42 child cobalt", parent)
        self.assertEqual(self._flush_cli().returncode, 0)
        self.assertEqual(self._statuses(), [
            ("committed", None), ("blocked", "dependency_not_committed")])
        self.assertEqual(self._flush()[0], [])

    def test_an_older_local_answer_does_not_end_a_child(self):
        """Item 88, for ``ops-flush --local``: another flush commits the parent
        while this one waits for apply-ops."""
        from storelib import cli as cli_mod
        parent = self._add("a42 parent amber")
        child = self._add("a42 child cobalt", parent)
        last = self._add("a42 last walnut", child)

        def older_answer(*_args, **_kwargs):
            self.opqueue.mark_receipts(
                "local", [{"op_id": parent, "status": "committed"}], self.env)
            return subprocess.CompletedProcess([], 0, json.dumps({"receipts": [
                {"op_id": parent, "status": "rejected",
                 "error": "vector_preparation_retry"},
                *({"op_id": op_id, "status": "blocked",
                   "error": "dependency_not_committed"}
                  for op_id in (child, last))]}), "")

        with (redirect_stdout(io.StringIO()),
              mock.patch.object(subprocess, "run", older_answer)):
            self.assertEqual(
                cli_mod._cmd_ops_flush(None, mock.Mock(local=True)), 0)
        self.assertEqual(self._pending_ids(), [child, last])

    def test_a_dependency_that_is_no_id_is_refused(self):
        for value in ("", "  "):
            r = self._cli("supersede", {"id_or_dep": "x", "reason": "old"}, value)
            self.assertEqual((r.returncode, r.stdout), (2, ""), r.stderr)
            self.assertIn("--depends-on must be an operation ID", r.stderr)
        self.assertEqual(self._pending_ids(), [])


class TwoStoresOneDataFolderTest(LocalFlushBase):
    """Issue #765: a queued write reaches only the store it was queued for."""

    def _use(self, name):
        os.environ["ZMEM_STORE"] = os.path.join(self._tmp, name, name + ".sqlite")
        os.makedirs(os.path.dirname(os.environ["ZMEM_STORE"]), exist_ok=True)
        self.env = dict(os.environ)

    def test_a_flush_leaves_the_write_of_the_other_store(self):
        self._use("a")
        ids = self._enqueue(1)
        self._use("b")
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1])["count"], 0)
        if os.path.exists(os.environ["ZMEM_STORE"]):
            self.assertEqual(self._store_rows("a42"), 0)
        self._use("a")
        self.assertEqual(self._pending_ids(), ids)
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertEqual(self._store_rows("a42"), 1)

    def test_doctor_reports_the_earlier_queue_folders(self):
        import doctor
        self._use("a")
        for folder in (os.path.join(self._tmp, "a", "queue"),
                       os.path.join(self._tmp, "queue")):
            os.makedirs(folder)
            row = Path(folder) / "ops-local.jsonl"
            row.write_text('{"op_id": "old", "status": "pending"}\n',
                           encoding="utf-8")
            report = doctor._check_fleet_op_queue(Path(os.environ["ZMEM_STORE"]))
            self.assertEqual(report["status"], "warn", report)
            self.assertEqual(report["details"]["legacy_queue_paths"],
                             [str(Path(folder).resolve())])
            row.unlink()


class OneBatchTest(LocalFlushBase):
    """AC11 (issue #705, PRESERVING): 256 writes or fewer behave exactly as
    before (GREEN at base and at head)."""

    def test_one_batch(self):
        tag = "a42 ac11"
        self._enqueue(256, tag=tag)
        r = self._flush_cli()
        self.assertEqual(r.returncode, 0,
                         f"base behavior regressed: {r.stderr[:200]}")
        self.assertEqual(len(self._pending_ids()), 0)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out.get("count"), 256, out)
        # PC-8: the writes must be REALLY applied (rows in the real store).
        statuses = {rc.get("status") for rc in out.get("receipts") or []}
        self.assertEqual(statuses, {"committed"},
                         f"AC11: every receipt must be committed: {statuses}")
        self.assertEqual(self._store_rows(tag), 256,
                         "AC11: the 256 writes must exist in the store")




def _run_one(case, name):
    """Run one unittest check under the published module-level pytest name
    (published-argv parity) while the class form serves the CI direct
    runner. Re-raises the target assertion's own diagnostic."""
    import unittest as _ut
    suite = _ut.TestSuite([case(name)])
    runner = _ut.TextTestRunner(verbosity=0, stream=sys.stderr)
    result = runner.run(suite)
    for _test, text in (result.failures + result.errors):
        raise AssertionError(text)

def test_unstorable_target_does_not_block_later_chunks():
    _run_one(UnstorableTextTest,
             "test_unstorable_target_does_not_block_later_chunks")

def test_a_chunk_above_the_size_limit_is_flushed():
    _run_one(LargeQueueTest, "test_a_chunk_above_the_size_limit_is_flushed")

def test_a_write_above_the_size_limit_is_refused_alone():
    _run_one(LargeQueueTest, "test_a_write_above_the_size_limit_is_refused_alone")

def test_a_flush_leaves_the_write_of_the_other_store():
    _run_one(TwoStoresOneDataFolderTest,
             "test_a_flush_leaves_the_write_of_the_other_store")

def test_one_batch():
    _run_one(OneBatchTest, "test_one_batch")

def test_partial_failure():
    _run_one(PartialFailureTest, "test_partial_failure")

def test_more_than_one_batch():
    _run_one(MoreThanOneBatchTest, "test_more_than_one_batch")

if __name__ == "__main__":
    unittest.main()