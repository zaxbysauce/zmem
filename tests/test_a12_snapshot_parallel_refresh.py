"""Issue #714: parallel refreshes never publish a half-built offline snapshot.

At base every refresh builds in ``broker/payload-src/src.sqlite`` and
deletes an existing one first, so a refresh can publish the empty file that
a second refresh has just created. Nothing compares the built file with the
payload, and the publish moves the old snapshot away before the new one is
in place.

Drives the real ``fleet.snapshot`` module with fake hub objects and a temp
data dir per test.

Run: python tests/test_a12_snapshot_parallel_refresh.py
"""

from __future__ import annotations

import _store_guard  # noqa: F401  (issue #244 isolation guard)

import contextlib
import io
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "memory" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from fleet import snapshot as fsnap  # noqa: E402

WAIT_S = 60
NOW = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def make_row(content, namespace="user:global", ingested=NOW):
    values = {
        "id": str(uuid.uuid4()), "namespace": namespace, "type": "fact",
        "content": content, "tags": "", "source_ref": "", "confidence": 0.9,
        "signal": "test", "valid_from": ingested, "valid_until": "",
        "update_of": "", "taint": "trusted_internal",
        "ingestion_ts": ingested, "supersede_reason": "", "trust_score": 1.0,
        "applied_count": 0, "violated_count": 0, "embedding_model": "",
        "retrieval_count": 0, "surfaced_count": 0, "state_rev": 0,
    }
    return [values.get(c.strip()) for c in fsnap._SNAPSHOT_COLUMNS.split(",")]


def make_payload(count, tag="row", cls=dict):
    return cls(
        ok=True, principal="test", revocations=[], payload_bytes=64,
        rows=[make_row(f"{tag} {i}") for i in range(count)],
        snapshot_revision=count)


class HookedPayload(dict):
    """A payload that runs ``hooks[key]`` when the builder reads ``key``.

    The builder reads ``expiry`` after it has inserted the rows but before
    it commits them, and ``principal`` after the commit but before it copies
    the file.
    """

    hooks: dict = {}

    def get(self, key, default=None):
        hook = self.hooks.get(key)
        if hook is not None:
            hook()
        return super().get(key, default)


class Hub:
    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def snapshot(self, deadline_ms=None):
        self.calls += 1
        return self.payload


class SnapshotCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="zmem-a12-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {"ZMEM_STORE": str(self.tmp / "store.sqlite")}
        self.broker = self.tmp / "broker"
        self.scratch = self.broker / "payload-src"

    def refresh(self, payload):
        """Run one refresh; return (accepted, stderr)."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            accepted = fsnap._refresh(Hub(payload), self.env, None)
        return accepted, err.getvalue()

    def served(self):
        """The contents and metadata that an offline reader gets."""
        conn, meta = fsnap._load(self.env)
        self.assertIsNotNone(conn, "an offline reader found no snapshot")
        try:
            rows = {r[0] for r in conn.execute("SELECT content FROM memory")}
        finally:
            conn.close()
        self.assertEqual(fsnap._state(meta), "valid")
        return rows, meta

    def leftovers(self):
        """Every database file in the broker dir besides the snapshot."""
        return sorted(
            p.relative_to(self.broker).as_posix()
            for p in self.broker.rglob("*")
            if p.is_file() and ".sqlite" in p.name
            and p != self.broker / "snapshot.sqlite")

    def run_child(self, code, *args):
        """Start ``code`` in a process that can import this module as t."""
        prelude = ("import os, sys; sys.path[:0] = sys.argv[1:3]\n"
                   "import test_a12_snapshot_parallel_refresh as t\n")
        return subprocess.Popen(
            [sys.executable, "-X", "utf8", "-c", prelude + code,
             str(Path(__file__).resolve().parent), str(SCRIPTS_DIR), *args],
            env={**os.environ, **self.env}, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            text=True, encoding="utf-8")


class OverlapTest(SnapshotCase):
    def _overlap(self, run):
        """Start B while A is between its commit and its copy, and hold B
        between its insert and its commit until A has finished."""
        b_paused, b_done, a_done = (threading.Event() for _ in range(3))
        result = {}

        def pause_b():
            b_paused.set()
            a_done.wait(WAIT_S)

        payload_b = make_payload(50, "b", HookedPayload)
        payload_b.hooks = {"expiry": pause_b}

        def run_b():
            try:
                result["b"] = run(payload_b)
            except Exception as exc:  # noqa: BLE001 - judged by the caller
                result["b"] = exc
            finally:
                b_done.set()

        thread = threading.Thread(target=run_b, daemon=True)

        def start_b():
            if thread.ident is None:
                thread.start()
                deadline = time.monotonic() + WAIT_S
                while (not b_paused.is_set() and not b_done.is_set()
                       and time.monotonic() < deadline):
                    time.sleep(0.01)

        payload_a = make_payload(50, "a", HookedPayload)
        payload_a.hooks = {"principal": start_b}
        try:
            result["a"] = run(payload_a)
        except Exception as exc:  # noqa: BLE001 - judged by the caller
            result["a"] = exc
        finally:
            a_done.set()
        thread.join(WAIT_S)
        self.assertFalse(thread.is_alive(), "the second refresh hangs")
        return result

    def _assert_one_complete_payload(self, result):
        rows, _meta = self.served()
        self.assertIn(
            rows, ({f"a {i}" for i in range(50)}, {f"b {i}" for i in range(50)}),
            f"the valid snapshot holds {len(rows)} rows, not one complete "
            f"payload of 50; refresh results: {result!r}")

    def test_overlapping_refresh(self):
        result = self._overlap(self._refresh_without_capture)
        self._assert_one_complete_payload(result)
        self.assertTrue(result["a"], result)

    def _refresh_without_capture(self, payload):
        # redirect_stderr is process-wide, so two threads must not use it.
        return fsnap._refresh(Hub(payload), self.env, None)

    def test_overlapping_builds_without_the_lock(self):
        # The scratch files must be private even where the lock cannot help.
        result = self._overlap(
            lambda payload: fsnap._build_from_payload(payload, self.env))
        self._assert_one_complete_payload(result)
        for name in ("a", "b"):
            self.assertIsInstance(result[name], Path, result)
        self.assertEqual(self.leftovers(), [])

    def test_second_refresh_does_not_overtake_the_first(self):
        # Two fetches in flight could publish the older answer last and
        # bring back rows that the hub has revoked in between.
        inner = {}
        hub_b = Hub(make_payload(1, "newer"))

        def refresh_b():
            if "b" not in inner:
                inner["b"] = fsnap._refresh(hub_b, self.env, None)

        payload_a = make_payload(1, "older", HookedPayload)
        payload_a.hooks = {"principal": refresh_b}
        accepted, err = self.refresh(payload_a)
        self.assertTrue(accepted, err)
        self.assertEqual((inner["b"], hub_b.calls), (False, 0))
        self.assertEqual(err, "", "a refresh in progress is not a failure")
        self.assertTrue(fsnap._refresh(hub_b, self.env, None))
        self.assertEqual(self.served()[0], {"newer 0"})


class VerifyTest(SnapshotCase):
    def test_short_build_is_not_published(self):
        self.assertTrue(self.refresh(make_payload(3, "old"))[0])
        before = self.served()
        real = fsnap.build_snapshot

        def lossy(**kwargs):
            conn = sqlite3.connect(kwargs["source_store"])
            conn.execute("DELETE FROM memory WHERE content = 'new 0'")
            conn.commit()
            conn.close()
            return real(**kwargs)

        with mock.patch.object(fsnap, "build_snapshot", lossy):
            accepted, err = self.refresh(make_payload(5, "new"))
        self.assertEqual(self.served(), before,
                         "a snapshot with 4 of 5 rows replaced the good one")
        self.assertFalse(accepted)
        self.assertIn("4", err)
        self.assertIn("5", err)
        self.assertEqual(self.leftovers(), [])

    def test_empty_payload_replaces_revoked_rows(self):
        # The hub answers with zero rows when the client may see nothing
        # any more. That is an answer, not a failed build.
        self.assertTrue(self.refresh(make_payload(3, "revoked"))[0])
        self.assertTrue(self.refresh(make_payload(0))[0])
        self.assertEqual(self.served()[0], set())
        self.assertNotIn(
            b"revoked 0", (self.broker / "snapshot.sqlite").read_bytes())

    def test_payload_without_rows_is_refused(self):
        self.assertTrue(self.refresh(make_payload(3, "old"))[0])
        payload = make_payload(0)
        del payload["rows"]
        self.assertFalse(self.refresh(payload)[0])
        self.assertEqual(len(self.served()[0]), 3)

    def test_every_shipped_namespace_is_kept(self):
        # The hub also counts activity on superseded rows, which it does not
        # ship. The client must not filter by activity a second time.
        payload = make_payload(1)
        payload["rows"].append(make_row(
            "dormant", "project:dormant", "2020-01-01T00:00:00Z"))
        accepted, err = self.refresh(payload)
        self.assertTrue(accepted, err)
        self.assertEqual(self.served()[0], {"row 0", "dormant"})


class PublishTest(SnapshotCase):
    def test_reader_gets_matching_metadata_after_a_crash_in_the_publish(self):
        self.assertTrue(self.refresh(make_payload(3, "old"))[0])
        real = os.replace

        class Crash(BaseException):
            """Like a killed process: no except clause handles it."""

        def crash_on_meta(src, dst, **kwargs):
            if Path(dst).name == "snapshot.meta.json":
                raise Crash
            return real(src, dst, **kwargs)

        with mock.patch.object(os, "replace", crash_on_meta), \
                self.assertRaises(Crash):
            self.refresh(make_payload(5, "new"))
        rows, meta = self.served()
        self.assertEqual(len(rows), meta["snapshot_revision"])

    def test_no_moment_without_a_snapshot(self):
        self.assertTrue(self.refresh(make_payload(3, "old"))[0])
        seen = []
        real = os.replace

        def watch(src, dst, **kwargs):
            result = real(src, dst, **kwargs)
            seen.append((self.broker / "snapshot.sqlite").is_file())
            return result

        with mock.patch.object(os, "replace", watch):
            self.assertTrue(self.refresh(make_payload(5, "new"))[0])
        self.assertTrue(seen and all(seen),
                        "snapshot.sqlite was missing during the publish")

    def test_publish_waits_for_a_reader(self):
        # Windows refuses to replace a file that a reader has open. The open
        # connection shows that on Windows, the fake refusals elsewhere.
        self.assertTrue(self.refresh(make_payload(3, "old"))[0])
        reader = sqlite3.connect(
            self.broker / "snapshot.sqlite", check_same_thread=False)
        reader.execute("SELECT COUNT(*) FROM memory").fetchone()
        closer = threading.Timer(1.5, reader.close)
        real = os.replace
        refusals = [PermissionError(13, "in use")] * 3

        def busy(src, dst, **kwargs):
            if Path(dst).name == "snapshot.sqlite" and refusals:
                raise refusals.pop()
            return real(src, dst, **kwargs)

        closer.start()
        try:
            with mock.patch.object(os, "replace", busy):
                accepted, err = self.refresh(make_payload(5, "new"))
        finally:
            closer.join()
        self.assertTrue(accepted, err)
        self.assertEqual(len(self.served()[0]), 5)

    def test_reader_that_never_closes_keeps_the_old_pair(self):
        self.assertTrue(self.refresh(make_payload(3, "old"))[0])
        before = self.served()
        with mock.patch.object(fsnap, "REPLACE_WAIT_S", 0.2, create=True), \
                mock.patch.object(os, "replace",
                                  side_effect=PermissionError(13, "in use")):
            self.assertFalse(self.refresh(make_payload(5, "new"))[0])
        self.assertEqual(self.served(), before)
        self.assertEqual(self.leftovers(), [])

    def test_parallel_processes_never_show_a_missing_or_mixed_pair(self):
        # Each writer publishes payloads whose revision is their row count.
        # They write until this test has read enough, on any machine.
        stop = self.broker.parent / "stop-writers"
        code = ("import itertools\n"
                "t.fsnap.REPLACE_WAIT_S = t.WAIT_S\n"
                "for i in itertools.cycle(range(6)):\n"
                "    if os.path.exists(sys.argv[4]):\n"
                "        break\n"
                "    t.fsnap._build_from_payload(\n"
                "        t.make_payload(int(sys.argv[3]) + i), dict(os.environ))\n")
        self.assertTrue(self.refresh(make_payload(7))[0])
        writers = [self.run_child(code, str(base), str(stop))
                   for base in (10, 100, 200)]
        reads, revisions, errors = 0, set(), []
        try:
            deadline = time.monotonic() + 2 * WAIT_S
            while ((reads <= 20 or len(revisions) <= 3)
                   and all(w.poll() is None for w in writers)
                   and time.monotonic() < deadline):
                rows, meta = self.served()
                self.assertEqual(len(rows), meta["snapshot_revision"])
                revisions.add(len(rows))
                reads += 1
            stop.touch()
        except BaseException:
            for writer in writers:
                writer.kill()
            raise
        finally:
            for writer in writers:
                errors.append(writer.communicate(timeout=WAIT_S)[1])
        self.assertEqual([w.returncode for w in writers], [0, 0, 0], errors)
        self.assertGreater(reads, 20)
        self.assertGreater(len(revisions), 3)
        self.assertEqual(self.leftovers(), [])


class ScratchTest(SnapshotCase):
    def test_scratch_is_owner_only(self):
        windows = os.name == "nt"
        modes = {}
        observed = set()
        main_files = {"src.sqlite", "snapshot.sqlite", "snapshot.meta.json"}

        def record():
            for path in self.scratch.rglob("*"):
                if windows:
                    if path.name in main_files:
                        observed.add(path)
                else:
                    modes[path.name] = stat.S_IMODE(path.stat().st_mode)

        payload = make_payload(2, "row", HookedPayload)
        payload.hooks = {"expiry": record, "principal": record}
        old_mask = os.umask(0o022)
        try:
            if windows:
                self._assert_windows_scratch_requests(payload, observed)
            else:
                self.assertTrue(self.refresh(payload)[0])
        finally:
            os.umask(old_mask)
        if not windows:
            self.assertTrue(modes)
            for name, mode in modes.items():
                self.assertFalse(mode & 0o077, f"{name}: {oct(mode)}")

    def _assert_windows_scratch_requests(self, payload, observed):
        # Assert the actual mode requests and publication, not Windows ACLs.
        directories, files = [], []
        mkdir, chmod = os.mkdir, os.chmod

        def observe_mkdir(path, mode=0o777, **kwargs):
            candidate = Path(path)
            if candidate.parent == self.scratch:
                directories.append((candidate, mode))
            return mkdir(path, mode, **kwargs)

        def observe_chmod(path, mode, **kwargs):
            candidate = Path(path)
            if candidate.parent.parent == self.scratch:
                files.append((candidate, mode))
            return chmod(path, mode, **kwargs)

        with mock.patch.object(os, "mkdir", new=observe_mkdir), \
                mock.patch.object(os, "chmod", new=observe_chmod):
            accepted, diagnostic = self.refresh(payload)
        self.assertTrue(accepted, diagnostic)
        self.assertEqual(len(directories), 2, "SNAPSHOT_DIR_MODES")
        source, publish = (path for path, _ in directories)
        self.assertNotEqual(source, publish, "SNAPSHOT_DIR_MODES")
        self.assertEqual([mode for _, mode in directories], [0o700, 0o700],
                         "SNAPSHOT_DIR_MODES")
        self.assertCountEqual(files, [(source / "src.sqlite", 0o600),
                                      (publish / "snapshot.sqlite", 0o600),
                                      (publish / "snapshot.meta.json", 0o600)],
                              "SNAPSHOT_FILE_MODES")
        self.assertIn(source / "src.sqlite", observed)
        self.assertTrue(observed <= {path for path, _ in files})
        self.assertEqual(self.served()[0], {"row 0", "row 1"})
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(list(self.scratch.iterdir()), [])

    def crash(self):
        child = self.run_child(
            "p = t.make_payload(3, 'crashed', t.HookedPayload)\n"
            "p.hooks = {'principal': lambda: os._exit(9)}\n"
            "t.fsnap._refresh(t.Hub(p), dict(os.environ), None)\n")
        err = child.communicate(timeout=WAIT_S)[1]
        self.assertEqual(child.returncode, 9, err)
        self.assertTrue(self.leftovers(), "fixture: the crash left nothing")

    def test_next_refresh_removes_a_new_crash_at_once(self):
        # The lock proves that no other refresh is running.
        self.crash()
        self.assertTrue(self.refresh(make_payload(2, "next"))[0])
        self.assertEqual(self.leftovers(), [])

    def test_new_scratch_stays_where_locks_do_not_work(self):
        # A pid of another machine or container looks dead from here.
        import sidecar_lock
        self.crash()
        before = self.leftovers()
        with mock.patch.object(sidecar_lock, "try_lock_nb",
                               side_effect=sidecar_lock.LockError("none")):
            self.assertTrue(self.refresh(make_payload(2, "next"))[0])
        self.assertEqual(self.leftovers(), before)

    def test_scratch_of_a_crashed_refresh_is_removed(self):
        self.crash()
        live = self.scratch / f"{os.getpid()}-live"
        live.mkdir()
        (live / "src.sqlite").write_bytes(b"another build of this process")
        for path in self.scratch.iterdir():
            os.utime(path, (time.time() - 1200,) * 2)
        accepted, err = self.refresh(make_payload(2, "next"))
        self.assertTrue(accepted, err)
        self.assertEqual(
            self.leftovers(), [f"payload-src/{live.name}/src.sqlite"],
            "the refresh must remove dead scratch files and no live ones")

    def test_old_fixed_name_leftovers_are_removed_when_stale(self):
        self.scratch.mkdir(parents=True)
        for path in (self.scratch / "src.sqlite",
                     self.broker / "snapshot.sqlite.tmp",
                     self.broker / "snapshot.prev.sqlite"):
            path.write_bytes(b"memory text")
            os.utime(path, (time.time() - 86400,) * 2)
        self.assertTrue(self.refresh(make_payload(1))[0])
        self.assertEqual(self.leftovers(), [])

    def test_metadata_survives_without_the_sidecar(self):
        self.assertTrue(self.refresh(make_payload(2))[0])
        sidecar = self.broker / "snapshot.meta.json"
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(self.served()[1], meta)
        sidecar.unlink()
        self.assertEqual(self.served()[1], meta)


# The issue names these two checks without a class.
def test_overlapping_refresh():
    _run_case(OverlapTest("test_overlapping_refresh"))


def test_short_build_is_not_published():
    _run_case(VerifyTest("test_short_build_is_not_published"))


def _run_case(case):
    result = unittest.TestResult()
    case.run(result)
    problems = result.failures + result.errors
    assert result.testsRun == 1 and not problems, problems[0][1]


if __name__ == "__main__":
    unittest.main(verbosity=2)
